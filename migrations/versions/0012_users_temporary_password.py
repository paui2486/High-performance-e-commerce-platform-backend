"""users.temporary_password_expires_at：管理員重設的臨時密碼（NULL = 一般密碼）

Revision ID: 0012
Revises: 0011

新增 nullable 欄位只改 catalog，瞬間完成。必須先執行 migration 再啟動新版 app。
"""
import sqlalchemy as sa
from alembic import op

revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")     # 理由同 0011
    op.add_column('users', sa.Column('temporary_password_expires_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    # 降級後臨時密碼會變成可直接登入的一般密碼：先讓它們失效，由管理員重新處理
    op.execute("UPDATE users SET hashed_password = '!' WHERE temporary_password_expires_at IS NOT NULL")
    op.drop_column('users', 'temporary_password_expires_at')
