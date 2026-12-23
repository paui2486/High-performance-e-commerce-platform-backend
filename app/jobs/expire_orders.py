"""
未付款訂單逾時取消 job（獨立程序，由 docker compose 的 order_expirer 服務執行）：

    python -m app.jobs.expire_orders            # 常駐，每 ORDER_EXPIRY_INTERVAL_SECONDS 掃描一次
    python -m app.jobs.expire_orders --once     # 只跑一輪（cron / 手動補跑）

為什麼不放在 API 程序裡（FastAPI startup 背景 task）：
- API 有 2 個容器 × 2 個 worker，每個 worker 都會跑一份；雖然 SKIP LOCKED 讓重複執行也安全，
  但白白多 4 倍查詢，且 API 擴容時 job 數量跟著變。
- job 的例外、記憶體、DB 連線與 API 請求互相隔離；job 掛掉不影響下單，反之亦然。
- 獨立程序能有自己的 /metrics 與告警（OrderExpirerDown / OrderExpirerStalled）。

正確性不依賴「只有一個 expirer」：每批在一筆交易中以 FOR UPDATE SKIP LOCKED 認領訂單，
多個 expirer 同時執行也不會重複歸還庫存（見 order_repo.expire_overdue_batch）。
"""
import argparse
import asyncio
import logging
import signal
import time
from datetime import timedelta

from prometheus_client import Counter, Gauge, start_http_server

from app.config import get_settings
from app.database import SessionLocal, engine, redis_client, start_endpoint_monitors, stop_endpoint_monitors
from app.models.order import OrderStatus
from app.observability.log import setup_logging
from app.observability.tracing import get_tracer, setup_tracing, shutdown_tracing
from app.observability.metrics import ORDER_TRANSITIONS
from app.repositories.order import order_repo
from app.services.flash_sale import count_unfinalized_overdue, finalize_ended_sales, prewarm_flash_sales
from app.services.product_cache import invalidate_marked

log = logging.getLogger("app.jobs.expire_orders")

ORDERS_EXPIRED = Counter("orders_expired_total", "Unpaid orders cancelled after the payment timeout")
EXPIRY_RUNS = Counter("order_expiry_runs_total", "Expiry sweep runs", ["result"])
LAST_SUCCESS = Gauge(
    "order_expiry_last_success_timestamp_seconds", "Unix time of the last successful expiry sweep"
)
PENDING_OVERDUE = Gauge(
    "orders_pending_overdue", "PENDING orders past the payment deadline after the last sweep"
)
FLASH_SALES_FINALIZED = Counter("flash_sales_finalized_total", "Flash sales settled (unsold quota returned to stock)")
# 結束超過 10 分鐘仍未結算的秒殺活動：處理中的搶購卡住（worker 停擺、inflight 計數不一致）
FLASH_SALES_UNFINALIZED = Gauge(
    "flash_sales_unfinalized_overdue", "Flash sales ended more than 10 minutes ago but not settled yet"
)

FLASH_USERS_PREWARMED = Counter("flash_sale_users_prewarmed_total",
                                "Subscribed buyers loaded into the user cache before a flash sale starts")
FLASH_PREWARM_RUNS = Counter("flash_sale_prewarm_runs_total", "Flash sale prewarm runs", ["result"])
for _r in ("success", "error"):
    FLASH_PREWARM_RUNS.labels(_r)


async def run_once(session_factory=SessionLocal, timeout: timedelta = None, batch_size: int = None) -> int:
    """
    掃描一輪：分批取消直到某批不足 batch_size。回傳本輪取消的訂單數。
    每批一筆交易：交易短、鎖持有時間短，不會長時間擋住付款或下單。
    """
    settings = get_settings()
    timeout = timeout or timedelta(minutes=settings.ORDER_PAYMENT_TIMEOUT_MINUTES)
    batch_size = batch_size or settings.ORDER_EXPIRY_BATCH_SIZE

    total = 0
    while True:
        async with session_factory() as db:
            try:
                ids = await order_repo.expire_overdue_batch(db, timeout, batch_size)
                await db.commit()
            except BaseException:
                await db.rollback()
                raise
            # 庫存已歸還：刪除這些商品的詳情快取（失敗只記錄，TTL 兜底）
            await invalidate_marked(db)
        if ids:
            total += len(ids)
            ORDERS_EXPIRED.inc(len(ids))
            ORDER_TRANSITIONS.labels(OrderStatus.PENDING.value, OrderStatus.CANCELLED.value).inc(len(ids))
            log.info("expired unpaid orders", extra={"fields": {
                "count": len(ids), "first_id": min(ids), "last_id": max(ids)}})
        if len(ids) < batch_size:
            break

    async with session_factory() as db:
        PENDING_OVERDUE.set(await order_repo.count_overdue(db, timeout))
    return total


async def settle_flash_sales(session_factory=SessionLocal, redis=redis_client) -> int:
    """秒殺結算：結束的活動把沒賣出的 quota 還回商品庫存（app/services/flash_sale.py）。回傳結算的活動數。"""
    finalized = await finalize_ended_sales(session_factory, redis, get_settings().FLASH_FINALIZE_GRACE_SECONDS)
    if finalized:
        FLASH_SALES_FINALIZED.inc(finalized)
    async with session_factory() as db:
        FLASH_SALES_UNFINALIZED.set(await count_unfinalized_overdue(db, 600))
    return finalized


async def prewarm(session_factory=SessionLocal, redis=redis_client) -> int:
    """
    秒殺開賣前預熱使用者快取（app/services/flash_sale.py prewarm_flash_sales）。
    失敗只記錄並計數，不讓逾時取消 / 結算這一輪失敗：預熱只影響效能，快取 Redis 故障時不該觸發 OrderExpirerStalled。
    """
    settings = get_settings()
    try:
        warmed = await asyncio.wait_for(prewarm_flash_sales(session_factory, redis),
                                        timeout=settings.ORDER_EXPIRY_SWEEP_TIMEOUT_SECONDS)
    except Exception:
        FLASH_PREWARM_RUNS.labels("error").inc()
        log.exception("flash sale prewarm failed")
        return 0
    FLASH_PREWARM_RUNS.labels("success").inc()
    if warmed:
        FLASH_USERS_PREWARMED.inc(warmed)
    return warmed


async def main(once: bool = False) -> None:
    settings = get_settings()
    setup_logging(settings.LOG_LEVEL, settings.LOG_FORMAT)
    setup_tracing("order-expirer", engines=[engine], settings=settings)
    tracer = get_tracer("app.jobs.expire_orders")
    if not once:
        start_http_server(settings.ORDER_EXPIRER_METRICS_PORT)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    log.info("order expirer started", extra={"fields": {
        "timeout_minutes": settings.ORDER_PAYMENT_TIMEOUT_MINUTES,
        "interval_seconds": settings.ORDER_EXPIRY_INTERVAL_SECONDS,
        "batch_size": settings.ORDER_EXPIRY_BATCH_SIZE,
        "once": once}})
    start_endpoint_monitors()
    try:
        while not stop.is_set():
            started = time.monotonic()
            try:
                # 每一輪一個 trace（逾時取消 + 秒殺結算 + 開賣前預熱），其中的 SQL / Redis 是子 span
                with tracer.start_as_current_span("order_expirer.sweep") as span:
                    count = await asyncio.wait_for(run_once(), timeout=settings.ORDER_EXPIRY_SWEEP_TIMEOUT_SECONDS)
                    settled = await asyncio.wait_for(settle_flash_sales(),
                                                     timeout=settings.ORDER_EXPIRY_SWEEP_TIMEOUT_SECONDS)
                    warmed = await prewarm()
                    span.set_attribute("orders.expired", count)
                    span.set_attribute("flash_sales.finalized", settled)
                    span.set_attribute("flash_sales.users_prewarmed", warmed)
                EXPIRY_RUNS.labels("success").inc()
                LAST_SUCCESS.set_to_current_time()
                log.debug("expiry sweep done", extra={"fields": {
                    "expired": count, "ms": round((time.monotonic() - started) * 1000, 1)}})
            except Exception as exc:
                # DB 暫時不可用 / 卡住等錯誤：記錄後下一輪重試；持續失敗會觸發 OrderExpirerStalled 告警。
                # 已 commit 的批次不受影響；被中斷的批次整筆 rollback，下一輪重新認領。
                EXPIRY_RUNS.labels("error").inc()
                if isinstance(exc, asyncio.TimeoutError):
                    log.error("expiry sweep timed out", extra={"fields": {
                        "timeout_seconds": settings.ORDER_EXPIRY_SWEEP_TIMEOUT_SECONDS}})
                else:
                    log.exception("expiry sweep failed")
                if once:
                    raise
            if once:
                break
            try:
                await asyncio.wait_for(stop.wait(), timeout=settings.ORDER_EXPIRY_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                pass
    finally:
        shutdown_tracing()
        await stop_endpoint_monitors()
        await engine.dispose()
        log.info("order expirer stopped")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--once", action="store_true", help="run a single sweep and exit")
    asyncio.run(main(once=parser.parse_args().once))
