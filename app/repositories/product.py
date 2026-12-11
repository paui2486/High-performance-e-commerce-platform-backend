from typing import List, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update, and_, or_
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
        
        # 明確排序，否則 PostgreSQL 不保證分頁結果穩定（可能重複或漏資料）
        if search:
            # 搜尋時刻意以 `id + 0` 排序，讓 planner 無法選擇「沿 PK 依序掃描再逐列過濾」：
            # PostgreSQL 對 ILIKE '%kw%' 的命中數估計是抽樣推測，一旦高估就會走 PK 掃描，
            # 罕見關鍵字可能掃過數萬列（實測 0.5 ms → 55 ms，且隨關鍵字隨機發生）。
            # 改為一律先用 trigram GIN index 取出命中列再 top-N 排序，成本與命中數成正比、可預期。
            # 代價：命中整張表的超泛用關鍵字較慢（10 萬筆約 45 ms）→ 長期解法見效能報告 Phase 2（全文檢索 / 搜尋引擎）。
            query = query.order_by(Product.id + 0)
        else:
            query = query.order_by(Product.id)
        query = query.offset(skip).limit(limit)
        result = await db.execute(query)
        return list(result.scalars().all())
    
    async def decrease_stock(
        self,
        db: AsyncSession,
        product_id: int,
        quantity: int
    ) -> bool:
        """
        原子扣減庫存。成功回傳 True；庫存不足（或商品不存在）回傳 False。

        以單一條件式 UPDATE 完成「檢查 + 扣減」，由 PostgreSQL row lock 序列化
        併發交易：後到的交易會等前一筆 commit 後重新評估 WHERE 條件，
        因此不會發生 read-modify-write 的 lost update（超賣）。
        """
        stmt = (
            update(Product)
            .where(Product.id == product_id, Product.stock_quantity >= quantity)
            .values(stock_quantity=Product.stock_quantity - quantity)
            .returning(Product.id)
            .execution_options(synchronize_session=False)
        )
        result = await db.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def increase_stock(
        self,
        db: AsyncSession,
        product_id: int,
        quantity: int
    ) -> None:
        """原子增加庫存（取消訂單時歸還）。"""
        stmt = (
            update(Product)
            .where(Product.id == product_id)
            .values(stock_quantity=Product.stock_quantity + quantity)
            .execution_options(synchronize_session=False)
        )
        await db.execute(stmt)


product_repo = ProductRepository()
