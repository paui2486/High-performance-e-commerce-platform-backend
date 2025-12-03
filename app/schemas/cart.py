from pydantic import BaseModel, field_validator
from typing import List, Optional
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


class Cart(BaseModel):
    items: List[CartItem]
    total_amount: Decimal
