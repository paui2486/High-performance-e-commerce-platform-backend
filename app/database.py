from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from typing import AsyncGenerator
import redis.asyncio as redis
from app.config import get_settings

settings = get_settings()

# 簡化：只使用一個引擎（開發環境）
# 生產環境再啟用讀寫分離
engine = create_async_engine(
    settings.DATABASE_WRITE_URI,
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    pool_recycle=settings.DB_POOL_RECYCLE,
    pool_pre_ping=settings.DB_POOL_PRE_PING,
    echo=settings.DEBUG,
)

# 向後兼容
write_engine = engine
read_engine = engine

# 建立 Session Maker
SessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)

# 向後兼容
WriteSessionLocal = SessionLocal
ReadSessionLocal = SessionLocal

# Redis 連線
redis_client = redis.Redis(
    host=settings.REDIS_HOST,
    port=settings.REDIS_PORT,
    password=settings.REDIS_PASSWORD if settings.REDIS_PASSWORD else None,
    db=settings.REDIS_DB,
    decode_responses=True
)


class Base(DeclarativeBase):
    pass


# 統一的資料庫依賴注入
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """取得資料庫連線（統一使用）"""
    async with SessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


# 向後兼容的別名
get_write_db = get_db
get_read_db = get_db
