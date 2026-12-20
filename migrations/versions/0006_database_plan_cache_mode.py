"""plan_cache_mode 改在資料庫層設定

Revision ID: 0006
Revises: 0005

asyncpg 一律使用 prepared statement；執行 5 次後 PostgreSQL 可能改用不看參數值的 generic plan。
對 ILIKE 搜尋 + ORDER BY id LIMIT 而言 generic plan 會沿 PK 逐列過濾（實測 0.8 ms → 51 ms 以上），
因此需要 plan_cache_mode = force_custom_plan。

原本由 app 在連線的 startup packet 帶入（asyncpg server_settings）。改經 PgBouncer（transaction pooling）後：
- PgBouncer 不轉送未知的 startup 參數，會直接拒絕連線（unsupported startup parameter）；
- 交易結束後 server 連線會換給別的 client，連線層的 SET 也不可靠。
改成 ALTER DATABASE … SET：之後建立的每條 server 連線都套用，不論是否經過 PgBouncer。
"""
from alembic import op

revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DO $$ BEGIN EXECUTE format('ALTER DATABASE %I SET plan_cache_mode = force_custom_plan', "
               "current_database()); END $$")


def downgrade() -> None:
    op.execute("DO $$ BEGIN EXECUTE format('ALTER DATABASE %I RESET plan_cache_mode', current_database()); END $$")
