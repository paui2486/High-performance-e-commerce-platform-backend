from typing import List, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_
from sqlalchemy.orm import selectinload
from app.models.cart import CartItem
from app.repositories.base import BaseRepository


class CartRepository(BaseRepository[CartItem]):
    def __init__(self):
        super().__init__(CartItem)
    
    async def get_user_cart_items(self, db: AsyncSession, user_id: int) -> List[CartItem]:
        query = select(CartItem).options(
            selectinload(CartItem.product)
        ).where(CartItem.user_id == user_id)
        
        result = await db.execute(query)
        return list(result.scalars().all())
    
    async def get_cart_item(
        self, 
        db: AsyncSession, 
        user_id: int, 
        product_id: int
    ) -> Optional[CartItem]:
        query = select(CartItem).where(
            and_(CartItem.user_id == user_id, CartItem.product_id == product_id)
        )
        result = await db.execute(query)
        return result.scalar_one_or_none()
    
    async def add_to_cart(
        self, 
        db: AsyncSession, 
        user_id: int, 
        product_id: int, 
        quantity: int
    ) -> CartItem:
        existing_item = await self.get_cart_item(db, user_id, product_id)
        
        if existing_item:
            existing_item.quantity += quantity
            await db.flush()
            await db.refresh(existing_item)
            return existing_item
        else:
            cart_item_data = {
                "user_id": user_id,
                "product_id": product_id,
                "quantity": quantity
            }
            return await self.create(db, obj_in=cart_item_data)
    
    async def clear_cart(self, db: AsyncSession, user_id: int) -> None:
        cart_items = await self.get_user_cart_items(db, user_id)
        for item in cart_items:
            await db.delete(item)
        await db.flush()


cart_repo = CartRepository()
