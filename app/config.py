import os
from functools import lru_cache
from pydantic_settings import BaseSettings
from pydantic import PostgresDsn, field_validator
from typing import Any, Dict, Optional


class Settings(BaseSettings):
    APP_NAME: str = "E-commerce Platform"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False
    SECRET_KEY: str
    
    DATABASE_WRITE_HOST: str = "localhost"
    DATABASE_WRITE_PORT: int = 5432
    DATABASE_WRITE_USER: str = "postgres"
    DATABASE_WRITE_PASSWORD: str
    DATABASE_WRITE_NAME: str = "ecommerce"
    DATABASE_WRITE_URI: Optional[str] = None
    
    DATABASE_READ_HOST: str = "localhost"
    DATABASE_READ_PORT: int = 5433
    DATABASE_READ_USER: str = "postgres"
    DATABASE_READ_PASSWORD: str
    DATABASE_READ_NAME: str = "ecommerce"
    DATABASE_READ_URI: Optional[str] = None
    
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    REDIS_PASSWORD: Optional[str] = None
    REDIS_DB: int = 0
    
    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    
    RATE_LIMIT_REQUESTS: int = 100
    RATE_LIMIT_WINDOW: int = 60
    
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_RECYCLE: int = 3600
    DB_POOL_PRE_PING: bool = True
    
    @field_validator("DATABASE_WRITE_URI", mode="before")
    @classmethod
    def assemble_write_db_connection(cls, v: Optional[str], info) -> Any:
        if isinstance(v, str) and v:
            return v
        values = info.data
        return f"postgresql+asyncpg://{values.get('DATABASE_WRITE_USER')}:{values.get('DATABASE_WRITE_PASSWORD')}@{values.get('DATABASE_WRITE_HOST')}:{values.get('DATABASE_WRITE_PORT')}/{values.get('DATABASE_WRITE_NAME')}"
    
    @field_validator("DATABASE_READ_URI", mode="before")
    @classmethod
    def assemble_read_db_connection(cls, v: Optional[str], info) -> Any:
        if isinstance(v, str) and v:
            return v
        values = info.data
        return f"postgresql+asyncpg://{values.get('DATABASE_READ_USER')}:{values.get('DATABASE_READ_PASSWORD')}@{values.get('DATABASE_READ_HOST')}:{values.get('DATABASE_READ_PORT')}/{values.get('DATABASE_READ_NAME')}"
    
    class Config:
        env_file = ".env"
        case_sensitive = True


@lru_cache()
def get_settings() -> Settings:
    return Settings()
