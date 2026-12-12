from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from typing import AsyncGenerator
from fastapi import Request
import redis.asyncio as redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from app.config import get_settings
from app.redis_breaker import BreakerRedis, CircuitBreaker

settings = get_settings()

# 簡化：只使用一個引擎（開發環境）
# 生產環境再啟用讀寫分離
engine = create_async_engine(
    settings.DATABASE_WRITE_URI,
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    pool_timeout=settings.DB_POOL_TIMEOUT,
    pool_recycle=settings.DB_POOL_RECYCLE,
    pool_pre_ping=settings.DB_POOL_PRE_PING,
    echo=settings.DEBUG,
    # plan_cache_mode = force_custom_plan 設在資料庫層（migration 0006），不再由 startup packet 帶入：
    # 經 PgBouncer 時未知的 startup 參數會被拒絕連線。
)

# 唯讀用：與 engine 共用同一個連線池，但以 AUTOCOMMIT 模式取用連線。
# asyncpg 在 autocommit 下不會送 BEGIN / COMMIT，唯讀請求的 DB 來回由 3 次降為 1 次。
# 在 READ COMMITTED 下每條 SQL 本來就各自取 snapshot，語意與包在交易中相同。
read_only_engine = engine.execution_options(isolation_level="AUTOCOMMIT")

# 向後兼容
write_engine = engine
read_engine = read_only_engine

_session_kwargs = dict(
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)

# 建立 Session Maker
SessionLocal = async_sessionmaker(bind=engine, **_session_kwargs)
ReadSessionLocal = async_sessionmaker(bind=read_only_engine, **_session_kwargs)

# 向後兼容
WriteSessionLocal = SessionLocal

_redis_common = dict(
    decode_responses=True,
    socket_timeout=settings.REDIS_SOCKET_TIMEOUT,
    socket_connect_timeout=settings.REDIS_CONNECT_TIMEOUT,
    # Redis 重啟 / 故障轉移後，連線池中的舊連線已被關閉，第一次使用會 ConnectionError。
    # 遇到 ConnectionError 立即重連重試一次（實測修正前 Redis 重啟後 10 個已登入請求有 4 個 503）。
    # 不對 TimeoutError 重試：Redis 卡住時重試只會讓每個請求多等一個 socket_timeout。
    # Retry 預設 supported_errors 也包含 TimeoutError，必須明確限縮
    retry=Retry(NoBackoff(), retries=1, supported_errors=(RedisConnectionError,)),
    retry_on_error=[RedisConnectionError],
)

def _redis(name: str, **kwargs) -> redis.Redis:
    """REDIS_BREAKER_ENABLED 時每條指令都經過 circuit breaker（Redis 卡住時快速失敗，見 app/redis_breaker.py）。"""
    if not settings.REDIS_BREAKER_ENABLED:
        return redis.Redis(**kwargs, **_redis_common)
    breaker = CircuitBreaker(name, settings.REDIS_BREAKER_FAILURE_THRESHOLD, settings.REDIS_BREAKER_RESET_SECONDS)
    return BreakerRedis(breaker=breaker, **kwargs, **_redis_common)


# 狀態 Redis：token 黑名單、限流計數。資料不可遺失，部署時須設 maxmemory-policy noeviction。
# 認證：設定 REDIS_USERNAME 時以 ACL 使用者登入（AUTH <user> <pass>），權限只限 app 用到的指令與 key 前綴；
# 未設定時為 default 使用者 + requirepass（本機開發）。
redis_client = _redis(
    "state",
    host=settings.REDIS_HOST, port=settings.REDIS_PORT, db=settings.REDIS_DB,
    username=settings.REDIS_USERNAME or None, password=settings.REDIS_PASSWORD or None,
)

# 快取 Redis：可被淘汰的資料（使用者快取）。未另外設定時與狀態 Redis 相同。
if settings.REDIS_CACHE_HOST:
    redis_cache_client = _redis(
        "cache",
        host=settings.REDIS_CACHE_HOST,
        port=settings.REDIS_CACHE_PORT or settings.REDIS_PORT,
        db=settings.REDIS_CACHE_DB,
        username=(settings.REDIS_CACHE_USERNAME or settings.REDIS_USERNAME) or None,
        password=(settings.REDIS_CACHE_PASSWORD or settings.REDIS_PASSWORD) or None,
    )
else:
    redis_cache_client = redis_client


class Base(DeclarativeBase):
    pass


# request.state 上存放寫入 session 的屬性名稱，供 CommitBeforeResponseRoute 在回應送出前 commit
WRITE_SESSION_STATE_KEY = "db_write_session"


async def get_db(request: Request) -> AsyncGenerator[AsyncSession, None]:
    """
    寫入用的資料庫 session。

    commit 不在這裡做：FastAPI 0.104 的 yield dependency 在回應「送出之後」才執行收尾，
    在這裡 commit 會造成 client 已收到 200、資料卻還沒持久化（commit 失敗時更是假成功）。
    commit 由 app.routing.CommitBeforeResponseRoute 在回應送出「之前」統一執行；
    走到這裡仍未結束的交易（endpoint 拋出例外、或回傳錯誤狀態碼）一律 rollback。
    """
    async with SessionLocal() as session:
        setattr(request.state, WRITE_SESSION_STATE_KEY, session)
        try:
            yield session
        finally:
            if session.in_transaction():
                await session.rollback()


async def get_read_db() -> AsyncGenerator[AsyncSession, None]:
    """唯讀用的資料庫 session（AUTOCOMMIT，不開交易、不需 commit）。"""
    async with ReadSessionLocal() as session:
        yield session


get_write_db = get_db
