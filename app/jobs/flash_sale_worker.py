"""
秒殺建單 worker（獨立程序，由 docker compose 的 flash_sale_worker 服務執行）：

    python -m app.jobs.flash_sale_worker

從 Redis Stream（fs:stream）以 consumer group 讀取搶到名額的請求，批次建立訂單
（app/services/flash_sale.py 的 process_entries）。

- 一批一筆交易，最多 FLASH_WORKER_BATCH_SIZE 筆：1,000 件秒殺約 2–3 批、數百毫秒內建完。
- 可以開多個（consumer group 會把 entry 分給不同 consumer），但一個就夠；
  同一場活動的 sold 列在多個 worker 間會互相等待列鎖，多開不會更快。
- 掛掉也不會遺失：entry 在 commit 並回報結果後才 ack。重啟時先處理自己上次認領卻沒 ack 的；
  其他 consumer 掛掉留下的，超過 FLASH_WORKER_CLAIM_IDLE_MS 後以 XAUTOCLAIM 接手。
- DB 暫時不可用：退避重試（0.5 → 10 秒），期間搶購照常進行、只是建單延後；backlog 告警會觸發。
"""
import asyncio
import logging
import os
import signal
import socket
import time

import redis.asyncio as aioredis
from prometheus_client import Counter, Gauge, Histogram, start_http_server
from opentelemetry.trace import SpanKind
from redis.exceptions import ResponseError

from app.config import get_settings
from app.database import SessionLocal, engine, start_endpoint_monitors, stop_endpoint_monitors
from app.observability.log import setup_logging
from app.observability.tracing import get_tracer, links_from_traceparents, setup_tracing, shutdown_tracing
from app.redis_sentinel import state_redis_kwargs
from app.services.flash_sale import GROUP, STREAM, process_entries

log = logging.getLogger("app.jobs.flash_sale_worker")
tracer = get_tracer("app.jobs.flash_sale_worker")

BATCHES = Counter("flash_worker_batches_total", "Batches processed by the flash sale worker", ["result"])
for _r in ("success", "error"):    # 先建成 0：第一個批次錯誤也能被 increase() 看到（見 metrics.py 的說明）
    BATCHES.labels(_r)
BATCH_SIZE = Histogram("flash_worker_batch_size", "Reservations per batch",
                       buckets=(1, 5, 10, 25, 50, 100, 200, 500, 1000))
BATCH_SECONDS = Histogram("flash_worker_batch_seconds", "Time to process one batch (DB + Redis)",
                          buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5))
BACKLOG = Gauge("flash_worker_backlog", "Reservations waiting in fs:stream (not yet turned into orders)")
LAST_LOOP = Gauge("flash_worker_last_loop_timestamp_seconds", "Unix time of the last worker loop iteration")


def make_redis(settings) -> aioredis.Redis:
    """worker 專用連線：XREADGROUP BLOCK 會等待最多 FLASH_WORKER_BLOCK_MS，socket timeout 必須比它長。"""
    return aioredis.Redis(**state_redis_kwargs(
        settings,
        decode_responses=True,
        socket_timeout=settings.FLASH_WORKER_BLOCK_MS / 1000 + 5,
        socket_connect_timeout=2,
        health_check_interval=30,
    ))


async def ensure_group(r: aioredis.Redis) -> None:
    try:
        # id=0：worker 比第一筆搶購晚啟動時，也會處理已經在 stream 裡的
        await r.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


async def _read(r: aioredis.Redis, consumer: str, state: dict, settings) -> list:
    batch = settings.FLASH_WORKER_BATCH_SIZE
    if state["own_pending"]:
        # 自己上次認領卻沒 ack 的（上次處理失敗或程序重啟）
        resp = await r.xreadgroup(GROUP, consumer, {STREAM: "0"}, count=batch)
        entries = resp[0][1] if resp else []
        if entries:
            return entries
        state["own_pending"] = False
    if time.monotonic() - state["last_claim"] > 10:
        state["last_claim"] = time.monotonic()
        result = await r.xautoclaim(STREAM, GROUP, consumer, min_idle_time=settings.FLASH_WORKER_CLAIM_IDLE_MS,
                                    start_id="0-0", count=batch)
        claimed = result[1]
        if claimed:
            log.warning("claimed %d reservations abandoned by another consumer", len(claimed))
            return claimed
    resp = await r.xreadgroup(GROUP, consumer, {STREAM: ">"}, count=batch, block=settings.FLASH_WORKER_BLOCK_MS)
    return resp[0][1] if resp else []


async def run(stop: asyncio.Event) -> None:
    settings = get_settings()
    consumer = os.environ.get("HOSTNAME") or socket.gethostname()
    r = make_redis(settings)
    state = {"own_pending": True, "last_claim": 0.0}
    backoff = 0.5
    group_ready = False
    try:
        while not stop.is_set():
            try:
                if not group_ready:
                    await ensure_group(r)
                    group_ready = True
                entries = await _read(r, consumer, state, settings)
                LAST_LOOP.set_to_current_time()
                BACKLOG.set(await r.xlen(STREAM))
                if not entries:
                    continue
                started = time.monotonic()
                # 一批一個 trace；以 span link 連到各搶購請求的 trace（一個 span 只能有一個父 span）
                with tracer.start_as_current_span(
                        "flash_sale.process_batch", kind=SpanKind.CONSUMER,
                        links=links_from_traceparents(f.get("tp", "") for _, f in entries if f),
                        attributes={"messaging.system": "redis", "messaging.destination.name": STREAM,
                                    "messaging.batch.message_count": len(entries)}) as span:
                    counts = await process_entries(SessionLocal, r, entries)
                    for outcome, n in counts.items():
                        span.set_attribute(f"flash_sale.{outcome}", n)
                elapsed = time.monotonic() - started
                BATCHES.labels("success").inc()
                BATCH_SIZE.observe(len(entries))
                BATCH_SECONDS.observe(elapsed)
                log.info("flash sale batch processed", extra={"fields": {
                    "entries": len(entries), "ms": round(elapsed * 1000, 1), **counts}})
                backoff = 0.5
            except Exception:
                BATCHES.labels("error").inc()
                log.exception("flash sale batch failed, retrying in %.1fs", backoff)
                group_ready = False            # 換了主節點時 group 可能還沒複寫過去；重建是冪等的
                state["own_pending"] = True    # 沒 ack 的留在自己的 pending，下一輪先重新處理
                try:
                    await asyncio.wait_for(stop.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 2.0)   # failover 期間排隊的搶購等 worker 恢復才成單，間隔不宜太長
    finally:
        await r.aclose(close_connection_pool=True)


async def main() -> None:
    settings = get_settings()
    setup_logging(settings.LOG_LEVEL, settings.LOG_FORMAT)
    setup_tracing("flash-sale-worker", engines=[engine], settings=settings)
    start_http_server(settings.FLASH_WORKER_METRICS_PORT)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    log.info("flash sale worker started", extra={"fields": {
        "batch_size": settings.FLASH_WORKER_BATCH_SIZE, "block_ms": settings.FLASH_WORKER_BLOCK_MS}})
    start_endpoint_monitors()
    try:
        await run(stop)
    finally:
        shutdown_tracing()
        await stop_endpoint_monitors()
        await engine.dispose()
        log.info("flash sale worker stopped")


if __name__ == "__main__":
    asyncio.run(main())
