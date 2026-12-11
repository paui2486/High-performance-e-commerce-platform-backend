from typing import List, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import and_, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import selectinload
from app.models.cart import CartItem
from app.repositories.base import BaseRepository


class CartRepository(BaseRepository[CartItem]):
    def __init__(self):
        super().__init__(CartItem)
    
    async def get_user_cart_items(
        self, db: AsyncSession, user_id: int, for_update: bool = False
    ) -> List[CartItem]:
        """
        for_update=True：鎖住這位使用者的購物車列（下單時使用）。
        下單交易期間，並發的「加入購物車」會等交易結束才執行，
        不會發生「讀完購物車後才加入的商品被清空、卻沒進訂單」。
        只鎖 cart_items（of=CartItem），商品列由扣庫存時依 product_id 順序鎖定，不會 deadlock。
        """
        query = select(CartItem).options(
            selectinload(CartItem.product)
        ).where(CartItem.user_id == user_id)
        if for_update:
            query = query.with_for_update(of=CartItem)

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
    
    async def clear_cart(
        self, db: AsyncSession, user_id: int, item_ids: Optional[List[int]] = None
    ) -> None:
        """
        一條 DELETE 清空（原本先 SELECT 全部再逐筆 DELETE，N 項就是 N+1 條 SQL）。

        item_ids：只刪除指定的列（下單時傳入「已讀取並鎖定」的那幾列）。
        FOR UPDATE 只鎖得住既有的列，下單期間並發 INSERT 的新商品不受影響；
        若以 user_id 整批刪除，會把這些「沒有進訂單的新商品」一起刪掉（實測 5/5 遺失）。
        """
        stmt = delete(CartItem).where(CartItem.user_id == user_id)
        if item_ids is not None:
            stmt = stmt.where(CartItem.id.in_(item_ids))
        await db.execute(stmt, execution_options={"synchronize_session": False})


cart_repo = CartRepository()
