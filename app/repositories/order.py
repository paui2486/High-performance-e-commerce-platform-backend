from typing import List, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc
from sqlalchemy.orm import selectinload
from app.models.order import Order, OrderItem
from app.repositories.base import BaseRepository
import uuid


class OrderRepository(BaseRepository[Order]):
    def __init__(self):
        super().__init__(Order)
    
    async def create_order_with_items(
        self, 
        db: AsyncSession, 
        order_data: dict, 
        order_items_data: List[dict]
    ) -> Order:
        order_number = f"ORD-{uuid.uuid4().hex[:12].upper()}"
        order_data["order_number"] = order_number
        
        order = await self.create(db, obj_in=order_data)
        
        for item_data in order_items_data:
            item_data["order_id"] = order.id
            db.add(OrderItem(**item_data))
        
        await db.flush()
        await db.refresh(order)
        return order
    
    async def get_user_orders(
        self, 
        db: AsyncSession, 
        user_id: int, 
        skip: int = 0, 
        limit: int = 100
    ) -> List[Order]:
        query = select(Order).options(
            selectinload(Order.order_items).selectinload(OrderItem.product)
        ).where(Order.buyer_id == user_id).order_by(desc(Order.created_at))
        
        query = query.offset(skip).limit(limit)
        result = await db.execute(query)
        return list(result.scalars().all())
    
    async def get_order_with_items(
        self, 
        db: AsyncSession, 
        order_id: int
    ) -> Optional[Order]:
        query = select(Order).options(
            selectinload(Order.order_items).selectinload(OrderItem.product)
        ).where(Order.id == order_id).execution_options(populate_existing=True)
        # populate_existing：庫存以 Core UPDATE 扣減，identity map 中的 Product 是舊值，需重新載入
        
        result = await db.execute(query)
        return result.scalar_one_or_none()


order_repo = OrderRepository()
