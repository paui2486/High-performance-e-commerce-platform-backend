from typing import List, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_, or_
from app.models.product import Product
from app.repositories.base import BaseRepository


class ProductRepository(BaseRepository[Product]):
    def __init__(self):
        super().__init__(Product)
    
    async def get_active_products(
        self, 
        db: AsyncSession, 
        skip: int = 0, 
        limit: int = 100,
        category: Optional[str] = None,
        search: Optional[str] = None
    ) -> List[Product]:
        query = select(Product).where(Product.is_active == True)
        
        if category:
            query = query.where(Product.category == category)
        
        if search:
            query = query.where(
                or_(
                    Product.name.ilike(f"%{search}%"),
                    Product.description.ilike(f"%{search}%")
                )
            )
        
        query = query.offset(skip).limit(limit)
        result = await db.execute(query)
        return list(result.scalars().all())
    
    async def update_stock(
        self, 
        db: AsyncSession, 
        product_id: int, 
        quantity_change: int
    ) -> Optional[Product]:
        product = await self.get(db, id=product_id)
        if product and product.stock_quantity + quantity_change >= 0:
            product.stock_quantity += quantity_change
            await db.flush()
            await db.refresh(product)
            return product
        return None


product_repo = ProductRepository()
