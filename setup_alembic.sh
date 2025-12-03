#!/bin/bash

# ============================================================================
# 設定 Alembic 資料庫遷移
# ============================================================================

set -e

GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
NC='\033[0m'

echo -e "${BLUE}📦 設定 Alembic 資料庫遷移...${NC}"
echo ""

# 確認在專案根目錄
if [ ! -d "migrations" ]; then
    mkdir -p migrations/versions
fi

# ============================================================================
# 1. 建立 migrations/script.py.mako
# ============================================================================
echo -e "${YELLOW}建立 Alembic 模板檔案...${NC}"

cat > migrations/script.py.mako << 'EOF'
"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
Create Date: ${create_date}

"""
from alembic import op
import sqlalchemy as sa
${imports if imports else ""}

# revision identifiers, used by Alembic.
revision = ${repr(up_revision)}
down_revision = ${repr(down_revision)}
branch_labels = ${repr(branch_labels)}
depends_on = ${repr(depends_on)}


def upgrade() -> None:
    ${upgrades if upgrades else "pass"}


def downgrade() -> None:
    ${downgrades if downgrades else "pass"}
EOF

echo -e "${GREEN}✓${NC} migrations/script.py.mako"
echo ""

# ============================================================================
# 2. 更新 migrations/env.py
# ============================================================================
echo -e "${YELLOW}更新 Alembic env.py...${NC}"

cat > migrations/env.py << 'EOF'
import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

# 導入 config 和 Base
from app.config import get_settings
from app.database import Base

# 導入所有模型以確保它們被註冊
from app.models import user, product, cart, order

config = context.config
settings = get_settings()

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = settings.DATABASE_WRITE_URI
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
    configuration["sqlalchemy.url"] = settings.DATABASE_WRITE_URI
    
    connectable = async_engine_from_config(
        configuration,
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
EOF

echo -e "${GREEN}✓${NC} migrations/env.py"
echo ""

# ============================================================================
# 3. 更新 alembic.ini
# ============================================================================
echo -e "${YELLOW}更新 alembic.ini...${NC}"

cat > alembic.ini << 'EOF'
[alembic]
script_location = migrations
prepend_sys_path = .
version_path_separator = os
sqlalchemy.url = postgresql+asyncpg://postgres:postgres@localhost/ecommerce

[loggers]
keys = root,sqlalchemy,alembic

[handlers]
keys = console

[formatters]
keys = generic

[logger_root]
level = WARN
handlers = console
qualname =

[logger_sqlalchemy]
level = WARN
handlers =
qualname = sqlalchemy.engine

[logger_alembic]
level = INFO
handlers =
qualname = alembic

[handler_console]
class = StreamHandler
args = (sys.stderr,)
level = NOTSET
formatter = generic

[formatter_generic]
format = %(levelname)-5.5s [%(name)s] %(message)s
datefmt = %H:%M:%S
EOF

echo -e "${GREEN}✓${NC} alembic.ini"
echo ""

# ============================================================================
# 4. 建立 __init__.py
# ============================================================================
touch migrations/__init__.py
echo -e "${GREEN}✓${NC} migrations/__init__.py"
echo ""

echo -e "${GREEN}✅ Alembic 設定完成！${NC}"
echo ""
echo -e "${BLUE}📋 檔案結構：${NC}"
tree migrations/ 2>/dev/null || ls -la migrations/
echo ""
