from typing import List, Optional, Tuple
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import selectinload
from app.models.cart import CartItem
from app.models.product import Product
from app.repositories.base import BaseRepository


class CartRepository(BaseRepository[CartItem]):
    def __init__(self):
        super().__init__(CartItem)
    
    async def get_user_cart_items(self, db: AsyncSession, user_id: int) -> List[CartItem]:
        # ORDER BY id：依加入順序顯示。沒有排序時，列被更新 / rollback 後實體位置改變，畫面順序會跳動
        query = select(CartItem).options(
            selectinload(CartItem.product)
        ).where(CartItem.user_id == user_id).order_by(CartItem.id)
        result = await db.execute(query)
        return list(result.scalars().all())

    async def take_cart_items(self, db: AsyncSession, user_id: int) -> List[Tuple[int, int]]:
        """
        下單用：一條 DELETE … USING products … RETURNING 同時「讀取、鎖定、移除」購物車中
        **上架中**的商品，回傳 [(product_id, quantity)]。下架商品不會被取出，留在購物車
        （購物車畫面會標示為 unavailable，使用者可自行移除）。

        - 被刪除的列在交易結束前保持鎖定：並發的「加入購物車」對同一商品的 upsert 會等待，
          commit 後該列已不存在，upsert 改為新增一列，留在購物車中。
        - DELETE 只作用於語句開始時已存在的列，下單期間並發加入的新商品不會被刪除、留在購物車。
        - 下單失敗（4xx）時交易 rollback，購物車原樣恢復。
        取代原本的 SELECT … FOR UPDATE + selectin 載入商品 + 最後的 DELETE（3 條 → 1 條）。
        """
        stmt = (
            delete(CartItem)
            .where(
                CartItem.user_id == user_id,
                Product.id == CartItem.product_id,   # 多表條件 → PostgreSQL DELETE … USING products
                Product.is_purchasable,              # 與購物車顯示、結帳檢查共用同一個判斷
            )
            .returning(CartItem.product_id, CartItem.quantity)
        )
        result = await db.execute(stmt, execution_options={"synchronize_session": False})
        return [(row[0], row[1]) for row in result.all()]
    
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
    
    async def add_quantity(
        self,
        db: AsyncSession,
        user_id: int,
        product_id: int,
        quantity: int
    ) -> CartItem:
        """
        原子 upsert：一條 SQL 完成「不存在就新增、存在就累加」，回傳累加後的結果。

        取代原本的「SELECT → Python 中 += → UPDATE / INSERT → refresh → 再 SELECT」（5 條 SQL）。
        原寫法在並發時會遺失更新：實測同一使用者並發加入 20 次，購物車只剩 4 個。
        """
        stmt = insert(CartItem).values(user_id=user_id, product_id=product_id, quantity=quantity)
        stmt = stmt.on_conflict_do_update(
            index_elements=[CartItem.user_id, CartItem.product_id],
            set_={"quantity": CartItem.quantity + stmt.excluded.quantity, "updated_at": func.now()},
        ).returning(CartItem)
        result = await db.execute(stmt, execution_options={"populate_existing": True})
        return result.scalar_one()
    
    async def set_quantity(
        self, db: AsyncSession, user_id: int, product_id: int, quantity: int
    ) -> Optional[CartItem]:
        """一條 UPDATE … RETURNING 設定數量；購物車沒有這個商品時回傳 None。"""
        stmt = (
            update(CartItem)
            .where(CartItem.user_id == user_id, CartItem.product_id == product_id)
            .values(quantity=quantity, updated_at=func.now())
            .returning(CartItem)
        )
        result = await db.execute(stmt, execution_options={"populate_existing": True})
        return result.scalar_one_or_none()

    async def has_items(self, db: AsyncSession, user_id: int) -> bool:
        stmt = select(CartItem.id).where(CartItem.user_id == user_id).limit(1)
        return (await db.execute(stmt)).first() is not None

    async def clear_cart(self, db: AsyncSession, user_id: int) -> None:
        """一條 DELETE 清空（原本先 SELECT 全部再逐筆 DELETE，N 項就是 N+1 條 SQL）。"""
        stmt = delete(CartItem).where(CartItem.user_id == user_id)
        await db.execute(stmt, execution_options={"synchronize_session": False})


cart_repo = CartRepository()
