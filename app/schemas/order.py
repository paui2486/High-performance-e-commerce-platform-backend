from pydantic import BaseModel, ConfigDict, field_validator
from typing import List, Optional
from decimal import Decimal
from datetime import datetime
from app.models.order import OrderStatus, PaymentStatus
from app.schemas.product import Product


class OrderItemBase(BaseModel):
    product_id: int
    quantity: int
    unit_price: Decimal
    
    @field_validator('quantity')
    @classmethod
    def validate_quantity(cls, v):
        if v <= 0:
            raise ValueError('數量必須大於 0')
        return v


class OrderItemCreate(OrderItemBase):
    pass


class OrderItemInDB(OrderItemBase):
    id: int
    order_id: int
    total_price: Decimal
    
    class Config:
        from_attributes = True


class OrderItem(OrderItemInDB):
    product: Product


class OrderBase(BaseModel):
    shipping_address: str
    notes: Optional[str] = None


class OrderCreate(OrderBase):
    pass


class OrderStatusUpdate(BaseModel):
    """
    賣家 / 管理員更新訂單狀態。
    只允許變更 status：payment_status 只能經由付款流程改變，notes 是買家填寫的內容。
    多送其他欄位會回 422，而不是默默忽略。
    """
    model_config = ConfigDict(extra="forbid")

    status: OrderStatus


# 向後相容的別名
OrderUpdate = OrderStatusUpdate


class OrderInDB(OrderBase):
    id: int
    order_number: str
    total_amount: Decimal
    status: OrderStatus
    payment_status: PaymentStatus
    buyer_id: int
    checkout_id: int
    # 這筆訂單的賣家；拆單功能上線前的跨賣家舊訂單為 null
    seller_id: Optional[int] = None
    # 秒殺訂單所屬的活動；一般訂單為 null
    flash_sale_id: Optional[int] = None
    created_at: datetime
    updated_at: datetime
    # 待付款訂單的付款期限（created_at + ORDER_PAYMENT_TIMEOUT_MINUTES）；逾時未付款會自動取消
    payment_deadline: Optional[datetime] = None
    
    class Config:
        from_attributes = True


class Order(OrderInDB):
    order_items: List[OrderItem] = []


class Checkout(BaseModel):
    """
    一次結帳。購物車含多個賣家的商品時拆成多筆訂單（orders，每筆只屬於一個賣家）；
    付款以 checkout 為單位一次完成，出貨、取消、退款以訂單為單位由各賣家處理。
    """
    model_config = ConfigDict(from_attributes=True)

    id: int
    checkout_number: str
    buyer_id: int
    total_amount: Decimal
    shipping_address: str
    notes: Optional[str] = None
    created_at: datetime
    payment_deadline: Optional[datetime] = None
    orders: List[Order] = []
