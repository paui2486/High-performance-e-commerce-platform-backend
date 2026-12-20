"""products.price > 0 CHECK constraint

Revision ID: 0002
Revises: 0001

先以 NOT VALID 加上約束：之後的 INSERT / UPDATE 立即受檢查，且不需掃描整張表（不長時間鎖表）。
若既有資料全部合規就接著 VALIDATE；若有違規資料，migration 不失敗、也不擅自修改資料，
只輸出警告。修正資料後手動執行：
    ALTER TABLE products VALIDATE CONSTRAINT ck_products_price_positive;
"""
from alembic import op
import sqlalchemy as sa

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE products ADD CONSTRAINT ck_products_price_positive CHECK (price > 0) NOT VALID"
    )
    bind = op.get_bind()
    violations = bind.execute(sa.text("SELECT count(*) FROM products WHERE price <= 0")).scalar()
    if violations:
        print(
            f"WARNING: {violations} product(s) have price <= 0; constraint added as NOT VALID "
            "(new writes are checked). Fix the data, then run: "
            "ALTER TABLE products VALIDATE CONSTRAINT ck_products_price_positive;"
        )
    else:
        op.execute("ALTER TABLE products VALIDATE CONSTRAINT ck_products_price_positive")


def downgrade() -> None:
    op.execute("ALTER TABLE products DROP CONSTRAINT IF EXISTS ck_products_price_positive")
