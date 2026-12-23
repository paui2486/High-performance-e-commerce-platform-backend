from sqlalchemy import URL
from sqlalchemy.ext.asyncio import create_async_engine, AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from typing import AsyncGenerator, Optional
from fastapi import Request
import redis.asyncio as redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from app.config import get_settings
from app.db_endpoints import EndpointSet, parse_hosts
from app.redis_breaker import BreakerRedis, CircuitBreaker
from app.redis_sentinel import mark_idle_stale, state_redis_kwargs

settings = get_settings()


def make_endpoints(name: str, hosts: Optional[str], port: int) -> EndpointSet:
    """連線路徑（可多個 PgBouncer）。"""
    return EndpointSet(name, parse_hosts(hosts or "", port), interval=settings.DATABASE_ENDPOINT_CHECK_INTERVAL,
                       timeout=settings.DATABASE_ENDPOINT_TIMEOUT, failures=settings.DATABASE_ENDPOINT_FAILURES)


def endpoint_connect_args(endpoints: EndpointSet) -> dict:
    return {"async_creator_fn": endpoints.connect} if endpoints.multiple else {}


primary_endpoints = make_endpoints("primary", settings.DATABASE_WRITE_HOST, settings.DATABASE_WRITE_PORT)
replica_endpoints = make_endpoints("replica", settings.DATABASE_REPLICA_HOST, settings.DATABASE_REPLICA_PORT)

# 主庫：所有寫入，以及需要讀到自己剛寫入資料的讀取（購物車、訂單、登入）。
# 能容忍落後的讀取另走唯讀副本（replica_engine，見 app/db_replica.py）。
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
    connect_args=endpoint_connect_args(primary_endpoints),
)
primary_endpoints.attach(engine)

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


def _replica_url() -> Optional[URL]:
    if not settings.DATABASE_REPLICA_HOST:
        return None
    return URL.create(
        "postgresql+asyncpg",
        username=settings.DATABASE_REPLICA_USER or settings.DATABASE_READ_USER,
        password=settings.DATABASE_REPLICA_PASSWORD or settings.DATABASE_READ_PASSWORD,
        host=parse_hosts(settings.DATABASE_REPLICA_HOST, settings.DATABASE_REPLICA_PORT)[0][0],
        port=settings.DATABASE_REPLICA_PORT,
        database=settings.DATABASE_REPLICA_NAME,
    )


def _make_replica_engine() -> Optional[AsyncEngine]:
    url = _replica_url()
    if url is None:
        return None
    replica = create_async_engine(
        url,
        # 副本只讀：AUTOCOMMIT 不送 BEGIN / COMMIT
        isolation_level="AUTOCOMMIT",
        pool_size=settings.DB_POOL_SIZE,
        max_overflow=settings.DB_MAX_OVERFLOW,
        pool_timeout=settings.DB_POOL_TIMEOUT,
        pool_recycle=settings.DB_POOL_RECYCLE,
        pool_pre_ping=settings.DB_POOL_PRE_PING,
        echo=settings.DEBUG,
        # 副本有問題時要快速失敗、改查主庫，而不是讓請求卡住：
        # timeout = 建立連線上限（asyncpg 預設 60 秒）；command_timeout = 單一查詢上限
        connect_args={
            "timeout": settings.REPLICA_QUERY_TIMEOUT_SECONDS,
            "command_timeout": settings.REPLICA_QUERY_TIMEOUT_SECONDS,
            **endpoint_connect_args(replica_endpoints),
        },
    )
    replica_endpoints.attach(replica)
    return replica


def start_endpoint_monitors() -> None:
    """開始探測各連線路徑（API 與背景 job 啟動時呼叫；只有一條路徑時不做任何事）。"""
    primary_endpoints.start(engine.url)
    if replica_engine is not None:
        replica_endpoints.start(replica_engine.url)


async def stop_endpoint_monitors() -> None:
    await primary_endpoints.stop()
    await replica_endpoints.stop()


# 唯讀副本（未設定 DATABASE_REPLICA_HOST 時為 None）。不要直接使用：經 app.db_replica.replica_read，
# 副本落後或故障時會自動改查主庫。
replica_engine: Optional[AsyncEngine] = _make_replica_engine()
ReplicaSessionLocal = (
    async_sessionmaker(bind=replica_engine, **_session_kwargs) if replica_engine is not None else None
)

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
        return redis.Redis(**kwargs)
    breaker = CircuitBreaker(name, settings.REDIS_BREAKER_FAILURE_THRESHOLD, settings.REDIS_BREAKER_RESET_SECONDS)
    client = BreakerRedis(breaker=breaker, **kwargs)
    breaker.on_failure = lambda: mark_idle_stale(client.connection_pool)
    return client


# 狀態 Redis：token 黑名單、限流計數。資料不可遺失，部署時須設 maxmemory-policy noeviction。
# 認證：設定 REDIS_USERNAME 時以 ACL 使用者登入（AUTH <user> <pass>），權限只限 app 用到的指令與 key 前綴；
# 未設定時為 default 使用者 + requirepass（本機開發）。
# 高可用：設定 REDIS_SENTINELS 時由 Sentinel 決定連到哪一台（app/redis_sentinel.py）。
redis_client = _redis("state", **state_redis_kwargs(settings, **_redis_common))

# 快取 Redis：可被淘汰的資料（使用者快取）。未另外設定時與狀態 Redis 相同。
if settings.REDIS_CACHE_HOST:
    redis_cache_client = _redis(
        "cache",
        host=settings.REDIS_CACHE_HOST,
        port=settings.REDIS_CACHE_PORT or settings.REDIS_PORT,
        db=settings.REDIS_CACHE_DB,
        username=(settings.REDIS_CACHE_USERNAME or settings.REDIS_USERNAME) or None,
        password=(settings.REDIS_CACHE_PASSWORD or settings.REDIS_PASSWORD) or None,
        **_redis_common,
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


def read_connection() -> AsyncConnection:
    """
    主庫唯讀連線（AUTOCOMMIT，`async with read_connection() as conn:`）。
    給只執行 Core 敘述、不需要 ORM 的熱路徑：比 AsyncSession 每次少約 0.1–0.2 ms CPU（報告 §7.31）。
    """
    return read_only_engine.connect()


def replica_connection() -> AsyncConnection:
    """唯讀副本連線。不要直接使用：經 app.db_replica.replica_read（含健康檢查與改查主庫）。"""
    return replica_engine.connect()


async def get_read_db() -> AsyncGenerator[AsyncSession, None]:
    """唯讀用的資料庫 session（AUTOCOMMIT，不開交易、不需 commit）。"""
    async with ReadSessionLocal() as session:
        yield session


get_write_db = get_db
