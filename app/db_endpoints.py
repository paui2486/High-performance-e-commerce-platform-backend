"""
資料庫連線的多路徑：DATABASE_WRITE_HOST / DATABASE_REPLICA_HOST 可用逗號列出多個 PgBouncer，
任一個（或它後面的 HAProxy）停止或卡住時，連線自動改走其他路徑。

- 建立連線：選正常、且本連線池目前連線最少的路徑；連不上就立刻試下一個。平常各路徑平均分擔。
  連上後先執行一次 SELECT 1：PgBouncer 後面的 HAProxy 停止時，登入仍會成功，查詢才失敗。
- 取用連線：連線已斷就當場重連（SQLAlchemy 只會在送出 SQL 失敗後才發現）。is_closed() 不需要網路來回。
- 探測：每個 process 對每條路徑各保持一條連線，每 DATABASE_ENDPOINT_CHECK_INTERVAL 秒執行 SELECT 1。
  走完整條路徑（PgBouncer → HAProxy → PostgreSQL），所以「行程還在但卡住」也能發現；
  這種情況 TCP 不會斷，沒有探測的話請求會一直等下去。
- 有請求遇到斷線時立即探測：HAProxy 停止時 PgBouncer 仍接受連線，否則每條閒置連線都要各自失敗一次。
- 判定故障：連續失敗 DATABASE_ENDPOINT_FAILURES 次，而且這段期間有其他路徑成功。
  所有路徑都失敗 = 資料庫本身的問題（例如主庫切換中），換路徑沒有用，不動作。
  判定後中斷該路徑上的所有連線：執行中的請求立即得到 503，而不是無限等待。
- 恢復：連續成功 2 次後重新使用，並在取用連線時逐步把連線移回，直到各路徑平均。

只有一個 host 時不做任何事，行為與原本的單一連線設定相同。
"""
import asyncio
import logging
import random
import time
import weakref
from typing import List, Optional, Tuple

import asyncpg
from sqlalchemy import event
from sqlalchemy.exc import DisconnectionError

from app.db_errors import is_db_unavailable
from app.observability.metrics import DB_ENDPOINT_FAILOVERS, DB_ENDPOINT_UP

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT = 3.0           # 單一路徑建立連線的上限
REBALANCE_INTERVAL = 0.5        # 恢復後每個 process 最快每隔這麼久移回一條連線
RECOVERY_SUCCESSES = 2
RETRY_DELAY = 0.1               # 探測失敗、或有請求遇到斷線時，這麼久之後就再探測，不等下一輪


def parse_hosts(value: str, default_port: int) -> List[Tuple[str, int]]:
    """'a,b:6433' → [('a', default_port), ('b', 6433)]"""
    result = []
    for item in value.split(","):
        host, _, port = item.strip().partition(":")
        if host:
            result.append((host, int(port) if port else default_port))
    return result


class Endpoint:
    def __init__(self, host: str, port: int):
        self.host, self.port, self.name = host, port, f"{host}:{port}"
        self.up = True
        self.failures = self.successes = 0
        self.first_failure = self.last_success = 0.0    # monotonic
        self.avoid_until = 0.0                          # 剛連不上：這段時間內排在最後
        self.connections: "weakref.WeakSet" = weakref.WeakSet()

    def open_connections(self) -> int:
        return sum(1 for c in self.connections if not c.is_closed())


class EndpointSet:
    def __init__(self, name: str, hosts: List[Tuple[str, int]], *, interval: float, timeout: float, failures: int,
                 connect=asyncpg.connect):
        self.name = name
        self.endpoints = [Endpoint(h, p) for h, p in hosts]
        self.interval, self.timeout, self.failures = interval, timeout, failures
        self._connect = connect
        self._next_rebalance = 0.0
        self._tasks: List[asyncio.Task] = []
        self._probe_kwargs: dict = {}
        self._wake = {e.name: asyncio.Event() for e in self.endpoints}

    @property
    def multiple(self) -> bool:
        return len(self.endpoints) > 1

    # ---- 建立 / 取用連線 ----

    async def connect(self, *args, **kwargs):
        """給 SQLAlchemy asyncpg dialect 的 async_creator_fn：host / port 由這裡決定，其餘參數照用。"""
        kwargs["timeout"] = timeout = min(kwargs.get("timeout") or CONNECT_TIMEOUT, CONNECT_TIMEOUT)
        now = time.monotonic()
        order = sorted(self.endpoints,
                       key=lambda e: (not e.up, e.avoid_until > now, e.open_connections(), random.random()))
        for i, endpoint in enumerate(order):
            kwargs.update(host=endpoint.host, port=endpoint.port)
            conn = None
            try:
                async with asyncio.timeout(timeout):
                    conn = await self._connect(*args, **kwargs)
                    await conn.execute("SELECT 1")
            except BaseException as exc:
                if conn is not None:
                    conn.terminate()
                if not (isinstance(exc, TimeoutError) or is_db_unavailable(exc)):
                    raise
                endpoint.avoid_until = time.monotonic() + self.interval * 2
                if i == len(order) - 1:
                    raise asyncpg.CannotConnectNowError(
                        f"no database path available ({endpoint.name}: {type(exc).__name__}: {exc})") from exc
            else:
                endpoint.connections.add(conn)
                return conn

    def attach(self, engine) -> None:
        """掛上取用連線時的檢查（engine 為 AsyncEngine）。"""
        if not self.multiple:
            return

        @event.listens_for(engine.sync_engine, "checkout")
        def _checkout(dbapi_connection, record, proxy):
            conn = dbapi_connection.driver_connection
            if conn.is_closed():
                raise DisconnectionError("connection was closed while idle")    # pool 會重新建立這一條
            if self._should_move(conn):
                raise DisconnectionError("rebalancing connections")

        @event.listens_for(engine.sync_engine, "handle_error")
        def _handle_error(context):
            # 預設任何一條連線中斷就把整個 pool 作廢，連正常路徑上的連線也要重建；
            # 已中斷的連線由上面的檢查個別處理
            context.invalidate_pool_on_disconnect = False
            if context.is_disconnect:
                for wake in self._wake.values():
                    wake.set()

    def _should_move(self, conn) -> bool:
        now = time.monotonic()
        if now < self._next_rebalance or not all(e.up and e.avoid_until <= now for e in self.endpoints):
            return False
        self._next_rebalance = now + self.interval      # 沒有不平均時也不需要每次取用都計算
        counts = [e.open_connections() for e in self.endpoints]
        current = next((n for e, n in zip(self.endpoints, counts) if conn in e.connections), None)
        if current is None or current - min(counts) < 2:
            return False
        self._next_rebalance = now + REBALANCE_INTERVAL
        return True

    # ---- 探測 ----

    def record(self, endpoint: Endpoint, error: Optional[BaseException]) -> None:
        now = time.monotonic()
        if error is None:
            endpoint.last_success = now
            endpoint.failures = 0
            endpoint.successes += 1
            if endpoint.successes == 1:
                # 剛從失敗中恢復：若其他路徑也都在失敗（主庫切換），它們多半也正要恢復，
                # 重新計算失敗次數，不讓第一條恢復的路徑害其他路徑立刻被判定故障
                for e in self.endpoints:
                    e.failures = 0
            if not endpoint.up and endpoint.successes >= RECOVERY_SUCCESSES:
                endpoint.up = True
                DB_ENDPOINT_UP.labels(self.name, endpoint.name).set(1)
                logger.info("Database path %s (%s) is back, moving connections to it", endpoint.name, self.name)
            return
        endpoint.successes = 0
        endpoint.failures += 1
        if endpoint.failures == 1:
            endpoint.first_failure = now
        if endpoint.up and endpoint.failures >= self.failures and any(
                e.up and not e.failures and e.last_success > endpoint.first_failure
                for e in self.endpoints if e is not endpoint):
            endpoint.up = False
            DB_ENDPOINT_UP.labels(self.name, endpoint.name).set(0)
            DB_ENDPOINT_FAILOVERS.labels(self.name, endpoint.name).inc()
            dropped = [c for c in endpoint.connections if not c.is_closed()]
            for conn in dropped:
                conn.terminate()
            logger.warning("Database path %s (%s) failed, dropped %d connections: %s: %s",
                           endpoint.name, self.name, len(dropped), type(error).__name__, error)

    async def _probe_loop(self, endpoint: Endpoint) -> None:
        conn = None
        wake = self._wake[endpoint.name]

        async def probe():
            nonlocal conn
            if conn is None or conn.is_closed():
                conn = await self._connect(host=endpoint.host, port=endpoint.port, timeout=self.timeout,
                                           statement_cache_size=0, **self._probe_kwargs)
            await conn.execute("SELECT 1")
        try:
            while True:
                try:
                    # 不用 wait_for：Python 3.11 的 wait_for 在取消與完成同時發生時會吞掉取消，stop() 會等不到結束
                    async with asyncio.timeout(self.timeout):
                        await probe()
                except Exception as exc:
                    if conn is not None:
                        conn.terminate()
                        conn = None
                    self.record(endpoint, exc)
                else:
                    self.record(endpoint, None)
                await asyncio.sleep(min(RETRY_DELAY, self.interval))
                if 0 < endpoint.failures < self.failures:
                    continue
                try:
                    async with asyncio.timeout(self.interval):
                        await wake.wait()
                except TimeoutError:
                    pass
                wake.clear()
        finally:
            if conn is not None:
                conn.terminate()

    def start(self, url) -> None:
        if not self.multiple or self._tasks:
            return
        self._probe_kwargs = dict(user=url.username, password=url.password, database=url.database)
        for e in self.endpoints:
            DB_ENDPOINT_UP.labels(self.name, e.name).set(1)
            self._tasks.append(asyncio.create_task(self._probe_loop(e), name=f"db-endpoint-{self.name}-{e.name}"))

    async def stop(self) -> None:
        tasks, self._tasks = self._tasks, []
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
