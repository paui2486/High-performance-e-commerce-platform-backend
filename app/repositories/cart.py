from typing import List, Optional, Tuple
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import and_, bindparam, delete, func, select, text, update
from sqlalchemy.orm import joinedload
from app.models.cart import CartItem
from app.models.product import Product
from app.repositories.base import BaseRepository


# 加入購物車的原子 upsert（CartRepository.add_quantity）。
# - 取代原本的「SELECT → Python 中 += → UPDATE / INSERT → refresh → 再 SELECT」（5 條 SQL）。
#   原寫法在並發時會遺失更新：實測同一使用者並發加入 20 次，購物車只剩 4 個。
# - 品項上限放在同一條 SQL 的 WHERE（INSERT … SELECT … WHERE 品項數 < 上限 OR 已在購物車中）：
#   已在購物車中的商品照常進入 ON CONFLICT 累加；新的一種且已達上限時不寫入、RETURNING 沒有列。
#   COUNT 走 (user_id, product_id) 唯一索引（Index Only Scan）；未達上限時 EXISTS 不會執行。
#   同一帳號並發新增不同商品時，各交易看不到彼此未 commit 的列，最多超出並發數：軟上限，目的是封住無限成長。
# - 為什麼寫成 text()：SQLAlchemy 無法快取 PostgreSQL 的 insert().on_conflict_do_update()（NO_CACHE_KEY），
#   每次執行都重新編譯：原本的 upsert 每次 1.47 ms CPU，加上品項上限的子查詢後 2.44 ms。
#   text() 可快取，0.44 ms（報告 §7.29）。直接在 session 的連線上執行、回傳 Core row（報告 §7.33）。
_ADD_QUANTITY_SQL = text("""
INSERT INTO cart_items (user_id, product_id, quantity)
SELECT :user_id, :product_id, :quantity
WHERE (SELECT count(*) FROM cart_items WHERE user_id = :user_id) < :max_items
   OR EXISTS (SELECT 1 FROM cart_items WHERE user_id = :user_id AND product_id = :product_id)
ON CONFLICT (user_id, product_id)
DO UPDATE SET quantity = cart_items.quantity + excluded.quantity, updated_at = now()
RETURNING id, user_id, product_id, quantity
""")


# 下單取出購物車（CartRepository.take_cart_items）：Core 敘述，直接在連線上執行
_CART = CartItem.__table__

# 改數量（CartRepository.set_quantity）：一條 UPDATE … RETURNING，模組層級預先建立。
# bind 參數不能與欄位同名（UPDATE 的 SET 會自動使用欄位名稱的參數，SQLAlchemy 執行時拋 CompileError），故加 b_ 前綴。
_SET_QUANTITY_STMT = (
    update(_CART)
    .where(_CART.c.user_id == bindparam("b_user_id"), _CART.c.product_id == bindparam("b_product_id"))
    .values(quantity=bindparam("b_quantity"), updated_at=func.now())
    .returning(_CART.c.id, _CART.c.user_id, _CART.c.product_id, _CART.c.quantity)
)
_TAKE_CART_ITEMS_STMT = (
    delete(_CART)
    .where(
        _CART.c.user_id == bindparam("user_id"),
        Product.id == _CART.c.product_id,   # 多表條件 → PostgreSQL DELETE … USING products
        Product.is_purchasable,             # 與購物車顯示、結帳檢查共用同一個判斷
    )
    .returning(_CART.c.product_id, _CART.c.quantity)
)


class CartRepository(BaseRepository[CartItem]):
    def __init__(self):
        super().__init__(CartItem)
    
    async def get_user_cart_items(self, db: AsyncSession, user_id: int) -> List[CartItem]:
        # ORDER BY id：依加入順序顯示。沒有排序時，列被更新 / rollback 後實體位置改變，畫面順序會跳動
        # 一條 SQL（JOIN products）。原本 selectinload 是兩條（購物車列 → 商品 IN (…)），
        # 每條 SQL 在 SQLAlchemy 端都有固定的編譯 / 結果處理成本：1 項時 CPU 1.58 → 0.91 ms（報告 §7.29）。
        # innerjoin：product_id NOT NULL 且有 FK，每個購物車項目必有商品
        query = select(CartItem).options(
            joinedload(CartItem.product, innerjoin=True)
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
        以 Core 在 session 的連線上執行（同一筆交易）：ORM bulk DELETE 每次 0.72 ms CPU，Core 0.30 ms（報告 §7.32）。
        """
        conn = await db.connection()
        result = await conn.execute(_TAKE_CART_ITEMS_STMT, {"user_id": user_id})
        return [(row[0], row[1]) for row in result]
    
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
        quantity: int,
        max_items: int,
    ) -> Optional[Row]:
        """
        原子 upsert：一條 SQL 完成「不存在就新增、存在就累加」，回傳累加後的 row（id, user_id, product_id, quantity）。
        購物車已有 max_items 種商品、且這是新的一種時不寫入，回傳 None（品項上限）。
        SQL 與設計理由見 _ADD_QUANTITY_SQL。在 session 的連線上執行（同一筆交易）。
        """
        conn = await db.connection()
        result = await conn.execute(
            _ADD_QUANTITY_SQL,
            {"user_id": user_id, "product_id": product_id, "quantity": quantity, "max_items": max_items},
        )
        return result.first()

    async def set_quantity(
        self, db: AsyncSession, user_id: int, product_id: int, quantity: int
    ) -> Optional[Row]:
        """一條 UPDATE … RETURNING 設定數量，回傳 row；購物車沒有這個商品時回傳 None。"""
        conn = await db.connection()
        result = await conn.execute(
            _SET_QUANTITY_STMT, {"b_user_id": user_id, "b_product_id": product_id, "b_quantity": quantity})
        return result.first()

    async def has_items(self, db: AsyncSession, user_id: int) -> bool:
        stmt = select(CartItem.id).where(CartItem.user_id == user_id).limit(1)
        return (await db.execute(stmt)).first() is not None

    async def clear_cart(self, db: AsyncSession, user_id: int) -> None:
        """一條 DELETE 清空（原本先 SELECT 全部再逐筆 DELETE，N 項就是 N+1 條 SQL）。"""
        stmt = delete(CartItem).where(CartItem.user_id == user_id)
        await db.execute(stmt, execution_options={"synchronize_session": False})


cart_repo = CartRepository()
