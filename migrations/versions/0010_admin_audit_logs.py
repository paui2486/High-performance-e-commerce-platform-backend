"""admin_audit_logs：管理員停用帳號 / 調整角色的稽核紀錄

Revision ID: 0010
Revises: 0009

只新增一張表，不改動既有資料。
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = '0010'
down_revision = '0009'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'admin_audit_logs',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('actor_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=True),
        sa.Column('target_user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('action', sa.String(32), nullable=False),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column('details', JSONB(), nullable=False),
    )
    op.create_index('ix_admin_audit_logs_target', 'admin_audit_logs', ['target_user_id', 'id'])


def downgrade() -> None:
    op.drop_table('admin_audit_logs')
