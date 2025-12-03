from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from contextlib import asynccontextmanager
import time

from app.config import get_settings
from app.database import write_engine, read_engine

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """應用程式生命週期管理"""
    print("🚀 Starting E-commerce Platform...")
    yield
    print("🔄 Shutting down E-commerce Platform...")
    await write_engine.dispose()
    await read_engine.dispose()


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="高流量電商平台後端 API",
    lifespan=lifespan
)

# CORS 中間件
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """全域例外處理器"""
    import traceback
    print(f"Global exception: {exc}")
    print(traceback.format_exc())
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
    """健康檢查端點"""
    return {
        "status": "healthy",
        "timestamp": time.time(),
        "version": settings.APP_VERSION
    }


# ============================================================================
# 註冊路由
# ============================================================================
print("開始註冊路由...")

try:
    from app.routers import auth
    app.include_router(auth.router, prefix="/api/v1")
    print("✓ 已註冊 auth 路由")
except Exception as e:
    print(f"✗ 無法註冊 auth 路由: {e}")
    import traceback
    traceback.print_exc()

try:
    from app.routers import products
    app.include_router(products.router, prefix="/api/v1")
    print("✓ 已註冊 products 路由")
except Exception as e:
    print(f"✗ 無法註冊 products 路由: {e}")
    import traceback
    traceback.print_exc()

try:
    from app.routers import cart
    app.include_router(cart.router, prefix="/api/v1")
    print("✓ 已註冊 cart 路由")
except Exception as e:
    print(f"✗ 無法註冊 cart 路由: {e}")
    import traceback
    traceback.print_exc()

try:
    from app.routers import orders
    app.include_router(orders.router, prefix="/api/v1")
    print("✓ 已註冊 orders 路由")
except Exception as e:
    print(f"✗ 無法註冊 orders 路由: {e}")
    import traceback
    traceback.print_exc()


@app.on_event("startup")
async def startup_event():
    """啟動時顯示所有路由"""
    print("\n" + "="*60)
    print("📋 已註冊的 API 路由：")
    print("="*60)
    api_routes = []
    for route in app.routes:
        if hasattr(route, "methods") and hasattr(route, "path"):
            if "/api/" in route.path:
                methods = ",".join(route.methods)
                api_routes.append(f"  {methods:8} {route.path}")
                print(f"  {methods:8} {route.path}")
    
    if not api_routes:
        print("  ⚠️  警告：未註冊任何 API 路由！")
    
    print("="*60 + "\n")
