from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

from app.models.user import UserRole
from app.schemas.user import UserInDB


class AdminUser(UserInDB):
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class AdminUserPage(BaseModel):
    items: List[AdminUser]
    next_before_id: Optional[int] = Field(None, description="下一頁帶入 before_id；null = 沒有下一頁")


class AdminReason(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: Optional[str] = Field(None, max_length=500, description="寫入稽核紀錄")


class AdminRoleChange(AdminReason):
    role: UserRole


class AdminActionResult(BaseModel):
    user: AdminUser
    changed: bool = Field(description="false = 原本就是這個狀態，沒有任何變更")
    delisted_products: int = Field(0, description="一併下架的商品數（帳號不再能販售時）")
    ended_flash_sales: int = Field(0, description="一併提前結束的秒殺活動數")
    open_orders_as_seller: int = Field(0, description="此賣家尚未出貨的訂單數，需由管理員處理")


class AdminAuditEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    created_at: datetime
    actor_id: Optional[int]
    target_user_id: int
    action: str
    reason: Optional[str]
    details: Dict[str, Any]
