import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import make_url
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

# 導入 config 和 Base
from app.config import get_settings
from app.database import Base, endpoint_connect_args, make_endpoints

# 導入所有模型以確保它們被註冊
from app.models import user, product, cart, order

config = context.config
settings = get_settings()

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def migration_url() -> str:
    """設定 DATABASE_MIGRATION_HOST 時經 HAProxy 連主庫，不經 PgBouncer（可用逗號列出多個）。"""
    url = make_url(settings.DATABASE_WRITE_URI)
    if settings.DATABASE_MIGRATION_HOST:
        url = url.set(host=settings.DATABASE_MIGRATION_HOST.split(",")[0], port=settings.DATABASE_MIGRATION_PORT)
    return url.render_as_string(hide_password=False)


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = migration_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run migrations in 'online' mode."""
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = migration_url()
    
    endpoints = make_endpoints("migration", settings.DATABASE_MIGRATION_HOST or settings.DATABASE_WRITE_HOST,
                               settings.DATABASE_MIGRATION_PORT if settings.DATABASE_MIGRATION_HOST
                               else settings.DATABASE_WRITE_PORT)
    connectable = async_engine_from_config(
        configuration,
        connect_args=endpoint_connect_args(endpoints),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
