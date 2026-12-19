"""checkouts：結帳依賣家拆單

Revision ID: 0008
Revises: 0007

結帳時購物車含多個賣家的商品，改為「一筆 checkout + 每個賣家一筆訂單」：
- checkouts：買家、總金額、收件資訊、Idempotency-Key（per buyer 唯一）。一次付款付整筆 checkout。
- orders.checkout_id（NOT NULL）、orders.seller_id（訂單內所有商品的賣家）。

既有資料（回填）：
- 每筆舊訂單建立一筆 1:1 的 checkout，id 與訂單相同（orders.checkout_id = orders.id），
  並複製 idempotency_key：上線前送出的請求重送時仍找得到原本的訂單。
- seller_id：訂單內商品只屬於一個賣家時填入；跨賣家的舊訂單維持 NULL（不拆，維持「只有管理員能處理」）。
  實際資料 101,319 筆訂單中只有 1 筆是跨賣家。

鎖與耗時：
- 回填是一條 UPDATE（每列只改寫一次）。10 萬筆實測數秒內完成；更大的表請改成依 id 分批回填，
  並在回填期間讓新程式碼也寫入 checkout_id（本專案停機部署，不需要）。
- FK 以 NOT VALID 建立再 VALIDATE：驗證時只取 SHARE UPDATE EXCLUSIVE 鎖，不擋讀寫。
- 索引以 CONCURRENTLY 建立（autocommit_block）。
"""
import sqlalchemy as sa
from alembic import op

revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'checkouts',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('checkout_number', sa.String(length=50), nullable=False, unique=True),
        sa.Column('buyer_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('total_amount', sa.Numeric(10, 2), nullable=False),
        sa.Column('shipping_address', sa.Text(), nullable=False),
        sa.Column('notes', sa.Text(), nullable=True),
        sa.Column('idempotency_key', sa.String(length=64), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.add_column('orders', sa.Column('checkout_id', sa.Integer(), nullable=True))
    op.add_column('orders', sa.Column('seller_id', sa.Integer(), nullable=True))

    # 舊訂單 → 1:1 checkout（沿用訂單 id 與時間）
    op.execute("""
        INSERT INTO checkouts (id, checkout_number, buyer_id, total_amount, shipping_address, notes,
                               idempotency_key, created_at, updated_at)
        SELECT id, 'CHK-' || substr(order_number, 5), buyer_id, total_amount, shipping_address, notes,
               idempotency_key, created_at, updated_at
        FROM orders
    """)
    op.execute("SELECT setval(pg_get_serial_sequence('checkouts', 'id'), "
               "GREATEST((SELECT max(id) FROM checkouts), 1))")
    op.execute("""
        UPDATE orders o
        SET checkout_id = o.id,
            seller_id = (
                SELECT CASE WHEN count(DISTINCT p.seller_id) = 1 THEN min(p.seller_id) END
                FROM order_items oi JOIN products p ON p.id = oi.product_id
                WHERE oi.order_id = o.id
            )
    """)
    op.alter_column('orders', 'checkout_id', nullable=False)
    op.execute("ALTER TABLE orders ADD CONSTRAINT orders_checkout_id_fkey "
               "FOREIGN KEY (checkout_id) REFERENCES checkouts (id) NOT VALID")
    op.execute("ALTER TABLE orders ADD CONSTRAINT orders_seller_id_fkey "
               "FOREIGN KEY (seller_id) REFERENCES users (id) NOT VALID")
    op.execute("ALTER TABLE orders VALIDATE CONSTRAINT orders_checkout_id_fkey")
    op.execute("ALTER TABLE orders VALIDATE CONSTRAINT orders_seller_id_fkey")

    with op.get_context().autocommit_block():
        op.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_orders_checkout_id ON orders (checkout_id)")
        op.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_orders_seller_id_created_at "
                   "ON orders (seller_id, created_at)")
        op.execute("CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_checkouts_buyer_idempotency_key "
                   "ON checkouts (buyer_id, idempotency_key) WHERE idempotency_key IS NOT NULL")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_orders_seller_id_created_at")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_orders_checkout_id")
    op.drop_constraint('orders_seller_id_fkey', 'orders', type_='foreignkey')
    op.drop_constraint('orders_checkout_id_fkey', 'orders', type_='foreignkey')
    op.drop_column('orders', 'seller_id')
    op.drop_column('orders', 'checkout_id')
    op.drop_table('checkouts')
