"""partial index for the unpaid-order expiry sweep

Revision ID: 0003
Revises: 0002

逾時取消 job 每 30 秒執行：
    SELECT ... FROM orders WHERE status = 'PENDING' AND created_at < now() - interval ...
沒有索引時每次都要掃描整張 orders 表。部分索引只收錄 PENDING 訂單，
大小只和「目前待付款的訂單數」有關，不隨歷史訂單成長。

CREATE INDEX CONCURRENTLY 不會長時間鎖表（不阻擋下單 / 付款寫入），
但不能在交易中執行，因此放在 autocommit_block。
"""
from alembic import op

revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_orders_pending_created_at "
            "ON orders (created_at) WHERE status = 'PENDING'"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_orders_pending_created_at")
