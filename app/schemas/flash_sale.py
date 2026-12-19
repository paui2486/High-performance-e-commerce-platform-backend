from datetime import datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class FlashSaleCreate(BaseModel):
    product_id: int = Field(ge=1, le=2**31 - 1)
    price: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    quota: int = Field(ge=1)
    starts_at: datetime
    ends_at: datetime

    @field_validator("starts_at", "ends_at")
    @classmethod
    def require_timezone(cls, v: datetime) -> datetime:
        # 沒有時區的時間無法判斷是哪一刻（伺服器、DB、Redis 可能在不同時區）
        if v.tzinfo is None:
            raise ValueError("must include a timezone, e.g. 2026-12-24T20:00:00+08:00")
        return v

    @model_validator(mode="after")
    def check_window(self):
        if self.ends_at <= self.starts_at:
            raise ValueError("ends_at must be after starts_at")
        return self


class FlashSale(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    product_id: int
    seller_id: int
    price: Decimal
    quota: int
    sold: int
    starts_at: datetime
    ends_at: datetime
    finalized_at: Optional[datetime] = None
    returned_quantity: Optional[int] = None
    created_at: Optional[datetime] = None


class FlashSaleStatus(FlashSale):
    # 目前可搶的名額（Redis 計數；已搶到但 worker 尚未建單的也已扣除）。活動結束後為 0
    remaining: int
    state: Literal["scheduled", "active", "ended"]


class FlashPurchase(BaseModel):
    shipping_address: str = Field(min_length=1, max_length=500)
    notes: Optional[str] = Field(default=None, max_length=500)


class Reservation(BaseModel):
    reservation_id: str
    # pending：已取得名額，訂單建立中；confirmed：訂單已建立（待付款）；failed：未成立，名額已放回
    status: Literal["pending", "confirmed", "failed"]
    order_id: Optional[int] = None
    checkout_id: Optional[int] = None
    reason: Optional[str] = None


class FlashSubscription(BaseModel):
    flash_sale_id: int
    subscribed: bool
