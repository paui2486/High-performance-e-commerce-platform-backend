import asyncio
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.config import get_settings
from app.database import ReadSessionLocal, engine, redis_cache_client, redis_client, replica_engine, start_endpoint_monitors, stop_endpoint_monitors
from app.db_replica import replica_monitor
from app.observability.db import instrument_engine
from app.observability.log import setup_logging
from app.observability.metrics import DB_POOL_TIMEOUTS, render as render_metrics
from app.observability.middleware import ObservabilityMiddleware
from app.observability.tracing import setup_tracing, shutdown_tracing
from app.routers import auth, cart, flash_sales, admin, orders, products

settings = get_settings()
setup_logging(settings.LOG_LEVEL, settings.LOG_FORMAT)
logger = logging.getLogger("app")

instrument_engine(engine)
if replica_engine is not None:
    instrument_engine(replica_engine, pool="replica")


# 在資料庫層設定（ALTER DATABASE … SET）的參數與其 migration
_EXPECTED_DB_SETTINGS = {
    "plan_cache_mode": ("force_custom_plan", "0006"),  # 否則搜尋退化成 generic plan（0.8 ms → 50 ms+）
    "jit": ("off", "0007"),                            # 否則每條新連線的型別查詢多 0.6–1.1 s 的 JIT 編譯
}


async def _check_database_settings() -> None:
    """
    漏跑 migration，或 PgBouncer 的 server 連線在 migration 之前就建立（ALTER DATABASE 只影響之後的新連線），
    效能會悄悄退化。啟動時抽查一條連線；不影響啟動（DB 暫時連不上也照常啟動）。
    """
    try:
        async with ReadSessionLocal() as db:
            actual = {name: (await db.execute(text(f"SHOW {name}"))).scalar() for name in _EXPECTED_DB_SETTINGS}
    except Exception as exc:
        logger.warning("Could not check database settings: %s", exc)
        return
    for name, (expected, migration) in _EXPECTED_DB_SETTINGS.items():
        if actual[name] != expected:
            logger.warning(
                "%s is %r, expected %r (migration %s): run `alembic upgrade head`, "
                "then restart pgbouncer and pgbouncer2 so their server connections pick up the database setting",
                name, actual[name], expected, migration)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """應用程式生命週期管理"""
    logger.info("Starting %s %s", settings.APP_NAME, settings.APP_VERSION)
    start_endpoint_monitors()
    await _check_database_settings()
    replica_monitor.start()
    yield
    logger.info("Shutting down")
    await replica_monitor.stop()
    await stop_endpoint_monitors()
    shutdown_tracing()
    await engine.dispose()
    await redis_client.aclose(close_connection_pool=True)   # Sentinel 模式的連線池由外部傳入，預設不會關
    if redis_cache_client is not redis_client:
        await redis_cache_client.aclose()


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="高流量電商平台後端 API",
    lifespan=lifespan,
    # FastAPI 內建的 telemetry 預設開啟，會和 ObservabilityMiddleware 重複產生 HTTP span / 指標
    telemetry={"tracing": False, "metrics": False, "logs": False, "auto_configure": False},
)

# CORS 中間件
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# 最後加入 = 最外層：計時涵蓋 CORS 與所有路由處理
app.add_middleware(
    ObservabilityMiddleware,
    access_log=settings.ACCESS_LOG,
    slow_request_ms=settings.SLOW_REQUEST_MS,
    debug=settings.DEBUG,
)
# 每個 uvicorn worker process import 本模組時各自初始化（匯出執行緒不跨 process）。
# HTTP server span 由 ObservabilityMiddleware 建立；這裡掛 SQL / Redis 的 span
setup_tracing("ecommerce-api", engines=[engine, replica_engine], settings=settings)


@app.exception_handler(PoolTimeoutError)
async def pool_timeout_handler(request: Request, exc: PoolTimeoutError):
    """連線池在 DB_POOL_TIMEOUT 秒內取不到連線：回 503 讓 client 稍後重試，而不是 500。"""
    DB_POOL_TIMEOUTS.inc()
    logger.warning("DB connection pool exhausted: %s", exc)
    return JSONResponse(
        status_code=503,
        content={"detail": "Service temporarily overloaded, please retry"},
        headers={"Retry-After": "1"},
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """
    最後防線。一般請求的未捕捉例外由 ObservabilityMiddleware 處理（帶 request_id）；
    只有發生在該 middleware 之外的例外才會到這裡。
    """
    logger.error("Unhandled exception", exc_info=exc)
    return JSONResponse(
        status_code=500,
        content={
            "detail": "Internal server error",
            "error": str(exc) if settings.DEBUG else "Something went wrong"
        }
    )


@app.get("/")
async def root():
    """根路徑"""
    return {
        "message": "Welcome to E-commerce Platform API",
        "version": settings.APP_VERSION,
        "docs": "/docs"
    }


@app.get("/health")
async def health_check():
    """Liveness：process 活著、event loop 有在跑。不檢查外部相依，避免 DB 抖動時被 orchestrator 誤殺重啟。"""
    return {
        "status": "healthy",
        "timestamp": time.time(),
        "version": settings.APP_VERSION
    }


async def _check_db() -> None:
    async with ReadSessionLocal() as db:
        await db.execute(text("SELECT 1"))


@app.get("/health/ready")
async def readiness_check():
    """Readiness：DB 與 Redis（狀態 / 快取）都可用才回 200，供負載平衡器 / k8s 決定是否導流量進來。"""
    checks = {}
    probes = [("database", _check_db), ("redis", redis_client.ping)]
    if redis_cache_client is not redis_client:
        probes.append(("redis_cache", redis_cache_client.ping))
    for name, probe in probes:
        try:
            await asyncio.wait_for(probe(), timeout=2)
            checks[name] = "ok"
        except Exception as exc:  # 探測失敗（含逾時）一律視為不可用
            checks[name] = f"error: {type(exc).__name__}"
    ready = all(v == "ok" for v in checks.values())
    # 副本不影響 readiness：不可用時讀取自動改走主庫，服務仍正常
    if replica_monitor.enabled:
        checks["replica"] = "ok" if replica_monitor.usable() else f"degraded: {replica_monitor.reason}"
    if not ready:
        logger.warning("Readiness check failed", extra={"fields": {"checks": checks}})
    return JSONResponse(status_code=200 if ready else 503,
                        content={"status": "ready" if ready else "not_ready", "checks": checks})


@app.get("/metrics", include_in_schema=False)
async def metrics():
    """Prometheus 抓取端點。nginx 不對外轉發此路徑，只有內部網路的 Prometheus 能存取。"""
    body, content_type = render_metrics()
    return Response(content=body, media_type=content_type)


# 註冊路由。任何一支 router import 失敗就讓啟動失敗（fail fast），
# 而不是缺了整組 API 仍然回報 healthy 上線。
for module in (auth, products, cart, orders, flash_sales, admin):
    app.include_router(module.router, prefix="/api/v1")
