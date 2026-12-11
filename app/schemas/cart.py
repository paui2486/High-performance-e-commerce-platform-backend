from pydantic import BaseModel, field_validator
from typing import List, Literal, Optional
from decimal import Decimal
from app.schemas.product import Product


class CartItemBase(BaseModel):
    product_id: int
    quantity: int
    
    @field_validator('quantity')
    @classmethod
    def validate_quantity(cls, v):
        if v <= 0:
            raise ValueError('數量必須大於 0')
        return v


class CartItemCreate(CartItemBase):
    pass


class CartItemUpdate(BaseModel):
    quantity: int
    
    @field_validator('quantity')
    @classmethod
    def validate_quantity(cls, v):
        if v <= 0:
            raise ValueError('數量必須大於 0')
        return v


class CartItemInDB(CartItemBase):
    id: int
    user_id: int
    
    class Config:
        from_attributes = True


class CartItem(CartItemInDB):
    product: Product
    subtotal: Optional[Decimal] = None
    # 是否可結帳。下架商品結帳時會略過（留在購物車）；庫存不足需調整數量後才能結帳
    available: bool = True
    unavailable_reason: Optional[Literal["inactive", "insufficient_stock"]] = None


class Cart(BaseModel):
    items: List[CartItem]
    total_amount: Decimal  # 只計入 available 的項目，等於結帳成功時的訂單金額
