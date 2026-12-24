from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB

from app.database import Base


class AdminAuditLog(Base):
    """管理員對帳號做的變更（app/services/admin_users.py）。與變更在同一個交易寫入，只新增、不修改。"""
    __tablename__ = "admin_audit_logs"

    id = Column(Integer, primary_key=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    actor_id = Column(Integer, ForeignKey("users.id"), nullable=True)     # NULL = 主機上的指令（app/jobs/set_user_role.py）
    target_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    action = Column(String(32), nullable=False)          # deactivate / activate / change_role
    reason = Column(Text, nullable=True)
    details = Column(JSONB, nullable=False)              # 變更前後的值、被下架的商品 id、提前結束的秒殺 id

    __table_args__ = (Index("ix_admin_audit_logs_target", "target_user_id", "id"),)
