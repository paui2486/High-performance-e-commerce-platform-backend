"""flash_sales：秒殺活動

Revision ID: 0009
Revises: 0008

- flash_sales：活動（商品、秒殺價、quota、時間窗、已售、結算）。建立活動時 quota 從商品庫存預留。
- orders.flash_sale_id：秒殺訂單所屬活動；部分唯一索引 (flash_sale_id, buyer_id) 保證每人每場一單。

新表、新的可為 NULL 欄位：不改寫既有資料，鎖很短。索引以 CONCURRENTLY 建立。
"""
import sqlalchemy as sa
from alembic import op

revision = '0009'
down_revision = '0008'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'flash_sales',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('product_id', sa.Integer(), sa.ForeignKey('products.id'), nullable=False),
        sa.Column('seller_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('price', sa.Numeric(10, 2), nullable=False),
        sa.Column('quota', sa.Integer(), nullable=False),
        sa.Column('sold', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('starts_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('ends_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('finalized_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('returned_quantity', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.CheckConstraint('quota > 0', name='ck_flash_sales_quota_positive'),
        sa.CheckConstraint('sold >= 0 AND sold <= quota', name='ck_flash_sales_sold_within_quota'),
        sa.CheckConstraint('price > 0', name='ck_flash_sales_price_positive'),
        sa.CheckConstraint('ends_at > starts_at', name='ck_flash_sales_window'),
    )
    op.create_index('ix_flash_sales_product_id', 'flash_sales', ['product_id'])
    op.create_index('ix_flash_sales_unfinalized_ends_at', 'flash_sales', ['ends_at'],
                    postgresql_where=sa.text('finalized_at IS NULL'))
    op.add_column('orders', sa.Column('flash_sale_id', sa.Integer(), nullable=True))
    op.create_foreign_key('orders_flash_sale_id_fkey', 'orders', 'flash_sales', ['flash_sale_id'], ['id'])
    with op.get_context().autocommit_block():
        op.create_index('uq_orders_flash_sale_buyer', 'orders', ['flash_sale_id', 'buyer_id'], unique=True,
                        postgresql_where=sa.text('flash_sale_id IS NOT NULL'), postgresql_concurrently=True)


def downgrade() -> None:
    op.drop_index('uq_orders_flash_sale_buyer', table_name='orders')
    op.drop_constraint('orders_flash_sale_id_fkey', 'orders', type_='foreignkey')
    op.drop_column('orders', 'flash_sale_id')
    op.drop_index('ix_flash_sales_unfinalized_ends_at', table_name='flash_sales')
    op.drop_index('ix_flash_sales_product_id', table_name='flash_sales')
    op.drop_table('flash_sales')
