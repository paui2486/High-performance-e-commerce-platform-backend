"""products.stock_quantity / is_active NOT NULL

Revision ID: 0005
Revises: 0004

可購買判斷（Product.is_purchasable / can_fulfill）同時在 Python 與 SQL 執行，
NULL 在兩邊的結果不同：Python 端 None >= 1 拋 TypeError（購物車、結帳 500），SQL 端靜默為 false。
資料庫層直接禁止 NULL，兩邊的輸入一致。

1. 回填：stock_quantity NULL → 0（不可販售）；is_active NULL → false（原本兩邊都視為下架）。
2. 不直接 SET NOT NULL（ACCESS EXCLUSIVE 鎖下全表掃描）：
   先加 CHECK … NOT VALID（瞬間）→ VALIDATE（只需 SHARE UPDATE EXCLUSIVE，不擋讀寫）
   → SET NOT NULL（PostgreSQL 12+ 看到已驗證的 CHECK 就跳過掃描）→ 刪除 CHECK。
   每一步都必須獨立 commit（autocommit_block）：同一筆交易裡，ADD CONSTRAINT 取得的
   ACCESS EXCLUSIVE 鎖會一直持有到交易結束，VALIDATE 不擋讀寫的好處就沒了。
"""
from alembic import op

revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None

COLUMNS = {"stock_quantity": "0", "is_active": "true"}
BACKFILL = {"stock_quantity": "0", "is_active": "false"}


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for col, default in COLUMNS.items():
            # 先設 default：回填之後、NOT NULL 之前新增的列也不會是 NULL
            op.execute(f"ALTER TABLE products ALTER COLUMN {col} SET DEFAULT {default}")
            op.execute(f"UPDATE products SET {col} = {BACKFILL[col]} WHERE {col} IS NULL")
            op.execute(f"ALTER TABLE products ADD CONSTRAINT ck_products_{col}_not_null "
                       f"CHECK ({col} IS NOT NULL) NOT VALID")
            op.execute(f"ALTER TABLE products VALIDATE CONSTRAINT ck_products_{col}_not_null")
            op.execute(f"ALTER TABLE products ALTER COLUMN {col} SET NOT NULL")
            op.execute(f"ALTER TABLE products DROP CONSTRAINT ck_products_{col}_not_null")


def downgrade() -> None:
    for col in COLUMNS:
        op.execute(f"ALTER TABLE products ALTER COLUMN {col} DROP NOT NULL")
        op.execute(f"ALTER TABLE products ALTER COLUMN {col} DROP DEFAULT")
