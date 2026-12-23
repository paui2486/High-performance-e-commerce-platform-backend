"""
唯讀副本路由：只有「能容忍落後」的讀取走副本，副本落後或故障時自動改查主庫。

哪些讀取可以走副本（目前只有商品列表 / 搜尋）：
- 可以：結果本來就允許舊幾秒的瀏覽型查詢。商品列表另有 PRODUCT_LIST_CACHE_TTL 秒的快取、不主動失效，
  副本再落後 REPLICA_MAX_LAG_SECONDS 秒不改變它的一致性等級。
- 不可以：
  - 購物車、訂單、結帳後的 GET：使用者剛寫入就讀，副本可能還沒有（read-your-writes）。
  - 登入、load_user：剛註冊 / 改密碼 / 停用的帳號要立即生效。
  - 商品詳情：寫入後會主動刪快取（app/services/product_cache.py）；刪除後的回填若讀到落後的副本，
    舊資料會被寫回快取一直留到 TTL，等於讓主動失效失去作用。
  - 任何「讀了之後要寫」的判斷（庫存、狀態）：一律在主庫交易內做。

健康判斷：每個 worker 背景每 REPLICA_CHECK_INTERVAL_SECONDS 秒探測一次（一條 SQL，經 PgBouncer 到副本）：
- pg_is_in_recovery() 為真（被 promote 的副本不再接收主庫的變更，不能再當副本用）
- WAL receiver 狀態為 streaming（斷線時 receive_lsn 停住、看起來「沒有落後」，必須另外檢查）
- 落後秒數 ≤ REPLICA_MAX_LAG_SECONDS。已收到的 WAL 都重播完 = 0；否則取兩個上界中較小者：
  a. now() - 最後重播交易的時間：主庫閒置一段時間後的第一筆寫入會嚴重高估
     （實測主庫閒置 70 秒後一筆 UPDATE，副本其實只慢幾毫秒，卻算出 70.7 秒）；
  b. 本 worker 連續觀察到「沒追上」的時間 + 一個探測間隔：持續大量寫入時副本每一瞬間都差一點點，
     這個值會一直累積而高估，但那時 a 很小。
  真的卡住（重播暫停、副本 I/O 跟不上）時兩者都會增加，才判定落後。
主庫中斷時（自動切換期間約 2–21 秒）副本會因為斷線而被判為不可用，但它的資料只是停在中斷的那一刻。
主庫也查不到時仍由副本回應（stale_read），讓商品瀏覽不中斷。

任一不符、探測失敗或逾時 → 不可用，直到下一次探測正常。請求在副本上失敗（連線中斷、逾時、
與 recovery 衝突被取消）時當場改查主庫並標記不可用，不等下一次探測。
"""
import asyncio
import logging
import time
from typing import Awaitable, Callable, Optional, Tuple, TypeVar

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.config import get_settings
from app.database import read_connection, replica_connection, replica_engine
from app.db_errors import PrimaryDown, is_db_unavailable
from app.observability.metrics import DB_REPLICA_HEALTHY, DB_REPLICA_LAG, DB_REPLICA_READS

logger = logging.getLogger(__name__)

T = TypeVar("T")

_PROBE_SQL = text("""
SELECT pg_is_in_recovery(),
       (SELECT status FROM pg_stat_wal_receiver),
       pg_last_wal_receive_lsn() = pg_last_wal_replay_lsn(),
       EXTRACT(EPOCH FROM now() - pg_last_xact_replay_timestamp())::float8
""")

# 副本上的查詢失敗時改查主庫的例外：DB 回報的錯誤（含連線中斷、與 recovery 衝突被取消）、
# 連線 / 查詢逾時（TimeoutError 是 OSError 的子類別）、副本連線池取不到連線
_FALLBACK_ERRORS = (DBAPIError, OSError, asyncio.TimeoutError, PoolTimeoutError)


class ReplicaMonitor:
    def __init__(self, engine: Optional[AsyncEngine], *, max_lag: float, interval: float, timeout: float):
        self.engine = engine
        self.max_lag = max_lag
        self.interval = interval
        self.timeout = timeout
        self.healthy = False          # 第一次探測成功前走主庫
        self.lag: Optional[float] = None
        self.reason = "not checked yet"
        self._behind_since: Optional[float] = None   # 開始連續觀察到「沒追上」的時間（monotonic）
        self._task: Optional[asyncio.Task] = None

    @property
    def enabled(self) -> bool:
        return self.engine is not None

    def usable(self) -> bool:
        return self.engine is not None and self.healthy

    async def _probe(self) -> Tuple[bool, Optional[str], Optional[bool], Optional[float]]:
        """(是否為 standby, WAL receiver 狀態, 已收到的 WAL 是否都重播完, 距最後重播交易的秒數)"""
        async with self.engine.connect() as conn:
            row = (await conn.execute(_PROBE_SQL)).one()
        return bool(row[0]), row[1], row[2], row[3]

    def _estimate_lag(self, caught_up: Optional[bool], replay_age: Optional[float]) -> float:
        if caught_up:
            self._behind_since = None
            return 0.0
        now = time.monotonic()
        if self._behind_since is None:
            self._behind_since = now
        behind_for = now - self._behind_since + self.interval
        return max(0.0, min(behind_for, replay_age if replay_age is not None else float("inf")))

    async def check_once(self) -> None:
        try:
            # command_timeout 已限制查詢；timeout 兜底（例如卡在建立連線）
            async with asyncio.timeout(self.timeout + 1):    # 不用 wait_for，原因見 app/db_endpoints.py
                in_recovery, status, caught_up, replay_age = await self._probe()
        except Exception as exc:
            self._behind_since = None
            self._set(False, self.lag, f"probe failed: {type(exc).__name__}: {exc}")
            return
        lag = self._estimate_lag(caught_up, replay_age)
        if not in_recovery:
            self._set(False, None, "not in recovery (promoted?)")
        elif status != "streaming":
            self._set(False, lag, f"WAL receiver is {status or 'not running'}")
        elif lag > self.max_lag:
            self._set(False, lag, f"lag {lag:.1f}s > {self.max_lag:g}s")
        else:
            self._set(True, lag, "ok")

    def mark_failed(self, exc: BaseException) -> None:
        """請求在副本上失敗：立即停用，等下一次探測恢復。"""
        if self.healthy:
            self._set(False, self.lag, f"query failed: {type(exc).__name__}: {exc}")

    def _set(self, healthy: bool, lag: Optional[float], reason: str) -> None:
        if healthy != self.healthy:
            if healthy:
                logger.info("Replica is healthy, routing lag-tolerant reads to it (lag %.3fs)", lag)
            else:
                logger.warning("Replica unavailable, routing reads to primary: %s", reason)
        self.healthy, self.lag, self.reason = healthy, lag, reason
        DB_REPLICA_HEALTHY.set(1 if healthy else 0)
        if lag is not None:
            DB_REPLICA_LAG.set(lag)

    async def _run(self) -> None:
        while True:
            await self.check_once()
            await asyncio.sleep(self.interval)

    def start(self) -> None:
        if self.engine is None or self._task is not None:
            return
        self._task = asyncio.create_task(self._run(), name="replica-monitor")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self.engine is not None:
            await self.engine.dispose()


_settings = get_settings()
replica_monitor = ReplicaMonitor(
    replica_engine,
    max_lag=_settings.REPLICA_MAX_LAG_SECONDS,
    interval=_settings.REPLICA_CHECK_INTERVAL_SECONDS,
    timeout=_settings.REPLICA_QUERY_TIMEOUT_SECONDS,
)


# 主庫剛失敗過：這段時間內的瀏覽查詢不再等主庫（PgBouncer 最多排隊 query_wait_timeout 秒），直接由副本回應
PRIMARY_RETRY_SECONDS = 1.0
_primary_down_until = 0.0


async def stale_read(fn: Callable[[AsyncConnection], Awaitable[T]], cause: BaseException) -> T:
    """
    主庫無法服務（cause）時由副本回應，不管副本是否落後。只給瀏覽型查詢使用，不可用於寫入前的判斷，
    呼叫端也不可把結果寫進「靠主動失效」的快取。沒有副本或副本也失敗時拋出 cause。
    """
    if replica_engine is None:
        raise cause
    try:
        async with replica_connection() as conn:
            result = await fn(conn)
    except _FALLBACK_ERRORS:
        raise cause
    DB_REPLICA_READS.labels("replica_stale").inc()
    return result


async def primary_read(fn: Callable[[AsyncConnection], Awaitable[T]]) -> T:
    """在主庫執行瀏覽型查詢。主庫剛失敗過時立即拋出例外，讓呼叫端改用 stale_read。"""
    global _primary_down_until
    if time.monotonic() < _primary_down_until:
        raise PrimaryDown("primary failed less than %.0fs ago" % PRIMARY_RETRY_SECONDS)
    try:
        async with read_connection() as conn:
            return await fn(conn)
    except Exception as exc:
        if replica_engine is not None and is_db_unavailable(exc):
            _primary_down_until = time.monotonic() + PRIMARY_RETRY_SECONDS
        raise


async def replica_read(fn: Callable[[AsyncConnection], Awaitable[T]], *, monitor: ReplicaMonitor = None) -> T:
    """
    在副本上執行 fn(conn)；副本不可用或執行失敗時改在主庫（唯讀 AUTOCOMMIT 連線）執行。

    fn 拿到的是 Core 連線（AsyncConnection），不是 ORM session：使用者只有商品列表 / 搜尋，
    以 Core 取 rows 直接產生 JSON，省下 session 與 ORM 物件的成本（報告 §7.31）。
    fn 可能被執行兩次（副本失敗後在主庫重跑），所以必須是純讀取；結果請在 fn 內處理完成。
    """
    monitor = monitor or replica_monitor
    if monitor.usable():
        try:
            async with replica_connection() as conn:
                result = await fn(conn)
        except _FALLBACK_ERRORS as exc:
            monitor.mark_failed(exc)
            DB_REPLICA_READS.labels("primary_error").inc()
            logger.warning("Replica read failed, retrying on primary: %s: %s", type(exc).__name__, exc)
        else:
            DB_REPLICA_READS.labels("replica").inc()
            return result
    elif monitor.enabled:
        DB_REPLICA_READS.labels("primary_unhealthy").inc()
    try:
        return await primary_read(fn)
    except Exception as exc:
        if not is_db_unavailable(exc):
            raise
        return await stale_read(fn, exc)
