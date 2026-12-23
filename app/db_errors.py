"""
判斷例外是不是「資料庫暫時無法服務」（主庫切換、重啟、連線中斷），而不是 SQL 或程式錯誤。

這類錯誤稍後重試就會成功，回 503 + Retry-After（app/observability/middleware.py），不回 500。
經 PgBouncer 時同一個故障會以不同形式出現：連線被切斷、登入失敗、排隊逾時、連到剛被降級的舊主庫。
"""
import asyncio

import asyncpg
from sqlalchemy.exc import DBAPIError

_SQLSTATES = (
    "08",       # connection exception（含 PgBouncer 的 query_wait_timeout、server_login_retry）
    "57P",      # admin / crash shutdown、cannot connect now
    "25P03",    # 交易閒置太久被中斷（PgBouncer / HAProxy 卡住時，見 patroni.yml）
    "25006",    # read-only transaction：連到剛降為副本的舊主庫
    "53300",    # too many connections
)


class PrimaryDown(Exception):
    """主庫剛失敗過，不再嘗試連線就直接失敗（app/db_replica.py 的 primary_read）。"""


def is_db_unavailable(exc: BaseException) -> bool:
    if isinstance(exc, PrimaryDown):
        return True
    if isinstance(exc, DBAPIError):
        if exc.connection_invalidated:
            return True
        exc = getattr(exc.orig, "__cause__", None) or exc.orig    # SQLAlchemy 包了一層，__cause__ 是 asyncpg 的例外
    if isinstance(exc, asyncpg.PostgresError):
        return (exc.sqlstate or "").startswith(_SQLSTATES)
    if isinstance(exc, asyncpg.InternalClientError):
        # 連線卡住後被資料庫中斷，asyncpg 的狀態錯亂：下一個指令（例如 COMMIT）沒有送出就失敗
        return "cannot switch to state" in str(exc)
    if isinstance(exc, asyncpg.InterfaceError):
        return "connection" in str(exc) and "clos" in str(exc)    # connection is closed / has been closed
    # 建立連線失敗或逾時。只認 asyncpg / asyncio 的連線路徑：其他 OSError（例如檔案）不是資料庫問題
    if isinstance(exc, (ConnectionError, asyncio.TimeoutError, OSError)):
        return _raised_by_asyncpg(exc)
    return False


def _raised_by_asyncpg(exc: BaseException) -> bool:
    tb = exc.__traceback__
    while tb is not None:
        if tb.tb_frame.f_globals.get("__name__", "").startswith("asyncpg."):
            return True
        tb = tb.tb_next
    return False
