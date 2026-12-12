"""order idempotency key

Revision ID: 0004
Revises: 0003

POST /orders/ 支援 Idempotency-Key header：
- orders.idempotency_key：nullable，PostgreSQL 11+ 新增 nullable 欄位只改 catalog，不重寫表、瞬間完成。
- (buyer_id, idempotency_key) 部分唯一索引：同一買家同一個 key 只會有一筆訂單。
  以 CONCURRENTLY 建立，不阻擋下單寫入；不能在交易中執行，因此放在 autocommit_block。
"""
import sqlalchemy as sa
from alembic import op

revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('orders', sa.Column('idempotency_key', sa.String(length=64), nullable=True))
    with op.get_context().autocommit_block():
        op.execute(
            "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_orders_buyer_idempotency_key "
            "ON orders (buyer_id, idempotency_key) WHERE idempotency_key IS NOT NULL"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS uq_orders_buyer_idempotency_key")
    op.drop_column('orders', 'idempotency_key')
