"""users.token_version：改密碼 / 登出所有裝置 / 停用帳號時 +1，先前發出的 token 全部失效

Revision ID: 0011
Revises: 0010

NOT NULL 加常數預設值：PostgreSQL 11+ 只改 catalog，不重寫表、瞬間完成。
既有 token 沒有版本，視為 0，升級後仍然有效。必須先執行 migration 再啟動新版 app（舊版 app 不受這個欄位影響）。
"""
import sqlalchemy as sa
from alembic import op

revision = '0011'
down_revision = '0010'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ALTER TABLE 需要短暫的獨佔鎖：等不到就失敗重跑，不讓它排在長交易後面、連帶擋住所有登入
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.add_column('users', sa.Column('token_version', sa.Integer(), server_default='0', nullable=False))


def downgrade() -> None:
    op.drop_column('users', 'token_version')
