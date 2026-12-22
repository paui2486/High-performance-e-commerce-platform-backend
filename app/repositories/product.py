from typing import Dict, List, Optional
from functools import lru_cache
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy import Integer, Select, bindparam, column, func, select, update, and_, or_
from sqlalchemy.dialects.postgresql import ARRAY
from app.models.product import Product
from app.repositories.base import BaseRepository
from app.schemas.product import PRODUCT_FIELDS
from app.services.product_cache import mark_products_changed


# 批次調整庫存的 (product_id, qty) 來源：FROM unnest(:ids::int[], :qtys::int[]) AS v(id, qty)。
# 不用 values(...).data(rows)：資料會被嵌入敘述結構，SQLAlchemy 無法產生 cache key（NO_KEY），
# 每次下單 / 取消都重新編譯，且每種品項數都是不同的 SQL。unnest 版不論幾項都是同一條已快取的敘述，
# CPU 每次 1.1–1.5 ms → 0.5 ms（報告 §7.30）。PostgreSQL 計畫：Nested Loop + products_pkey Index Scan。
_STOCK_ROWS = func.unnest(
    bindparam("ids", type_=ARRAY(Integer)), bindparam("qtys", type_=ARRAY(Integer))
).table_valued(column("id", Integer), column("qty", Integer)).render_derived(name="v")

_DECREASE_STOCK_STMT = (
    update(Product)
    .where(Product.id == _STOCK_ROWS.c.id, Product.can_fulfill(_STOCK_ROWS.c.qty))
    .values(stock_quantity=Product.stock_quantity - _STOCK_ROWS.c.qty)
    .returning(Product.id, Product.stock_quantity)
    .execution_options(synchronize_session=False)
)

_INCREASE_STOCK_STMT = (
    update(Product)
    .where(Product.id == _STOCK_ROWS.c.id)
    .values(stock_quantity=Product.stock_quantity + _STOCK_ROWS.c.qty)
    .execution_options(synchronize_session=False)
)


_LOCK_IDS_STMT = (
    select(Product.id)
    .where(Product.id.in_(bindparam("ids", expanding=True)))
    .order_by(Product.id)
    .with_for_update()
)


# 公開欄位（順序同 Product schema，product_json / products_json 依此順序產生 JSON）
_PUBLIC_COLUMNS = [Product.__table__.c[name] for name in PRODUCT_FIELDS]

# 下單鎖定商品：取公開欄位（回應中的商品資料）FOR UPDATE，以 Core 執行（ProductRepository.lock_for_order）
_LOCK_FOR_ORDER_STMT = (
    select(*_PUBLIC_COLUMNS)
    .where(Product.id.in_(bindparam("ids", expanding=True)))
    .order_by(Product.id)
    .with_for_update()
)

# 加入購物車 / 改數量：依 id 取商品（不論是否上架，由呼叫端以 Product 的可購買判斷決定）
_BY_ID_STMT = select(*_PUBLIC_COLUMNS).where(Product.id == bindparam("product_id"))

_DETAIL_STMT = select(*_PUBLIC_COLUMNS).where(
    Product.id == bindparam("product_id"), Product.is_active == True  # noqa: E712
)


@lru_cache(maxsize=None)
def _list_stmt(has_after: bool, has_category: bool, has_search: bool, has_skip: bool) -> Select:
    """
    列表 / 搜尋敘述依「有哪些條件」預先建立（最多 16 種），值一律是 bind 參數：
    每次請求不必重新組 SQL 表達式，也都命中 SQLAlchemy compiled cache。
    """
    stmt = select(*_PUBLIC_COLUMNS).where(Product.is_active == True)  # noqa: E712
    if has_after:
        stmt = stmt.where(Product.id > bindparam("after_id"))
    if has_category:
        stmt = stmt.where(Product.category == bindparam("category"))
    if has_search:
        pattern = bindparam("pattern")
        stmt = stmt.where(or_(Product.name.ilike(pattern), Product.description.ilike(pattern)))
        # 搜尋時刻意以 `id + 0` 排序，讓 planner 無法選擇「沿 PK 依序掃描再逐列過濾」：
        # PostgreSQL 對 ILIKE '%kw%' 的命中數估計是抽樣推測，一旦高估就會走 PK 掃描，
        # 罕見關鍵字可能掃過數萬列（實測 0.5 ms → 55 ms，且隨關鍵字隨機發生）。
        # 改為一律先用 trigram GIN index 取出命中列再 top-N 排序，成本與命中數成正比、可預期。
        # 代價：命中整張表的超泛用關鍵字較慢（10 萬筆約 45 ms）→ 長期解法見效能報告 Phase 2（全文檢索 / 搜尋引擎）。
        stmt = stmt.order_by(Product.id + 0)
    else:
        # 明確排序，否則 PostgreSQL 不保證分頁結果穩定（可能重複或漏資料）
        stmt = stmt.order_by(Product.id)
    if has_skip:
        stmt = stmt.offset(bindparam("skip"))
    return stmt.limit(bindparam("limit"))


def _stock_params(quantities: Dict[int, int]) -> dict:
    rows = sorted(quantities.items())
    return {"ids": [pid for pid, _ in rows], "qtys": [qty for _, qty in rows]}


class ProductRepository(BaseRepository[Product]):
    def __init__(self):
        super().__init__(Product)
    
    async def get_snapshot(self, db: AsyncSession, product_id: int) -> Optional[Product]:
        """
        依 id 取商品的公開欄位，建成 transient Product（不加入 session）；不存在回傳 None。
        供加入購物車 / 改數量做可購買判斷與組回應：只讀、不鎖定，不需要 ORM 查詢與 identity map。
        經 session 的 ORM 查詢每次 0.65 ms CPU，Core + transient 0.44 ms（報告 §7.33）。
        """
        conn = await db.connection()
        row = (await conn.execute(_BY_ID_STMT, {"product_id": product_id})).first()
        return None if row is None else Product(**row._mapping)

    async def get_active_row(self, conn: AsyncConnection, product_id: int) -> Optional[Row]:
        """商品詳情：上架商品的公開欄位（順序同 PRODUCT_FIELDS），不存在或已下架回傳 None。"""
        return (await conn.execute(_DETAIL_STMT, {"product_id": product_id})).first()

    async def list_active_rows(
        self,
        conn: AsyncConnection,
        skip: int = 0,
        limit: int = 100,
        category: Optional[str] = None,
        search: Optional[str] = None,
        after_id: Optional[int] = None,
    ) -> List[Row]:
        """
        上架商品列表的公開欄位（順序同 PRODUCT_FIELDS），以 Core 取 rows（不建 ORM 物件）。

        after_id（keyset pagination）：只取 id > after_id 的商品，沿 PK index 直接定位起點，
        成本與頁深無關；skip（OFFSET）必須先掃過並丟棄前面所有列，第 9 萬筆要掃 9 萬列。
        """
        stmt = _list_stmt(after_id is not None, bool(category), bool(search), bool(skip))
        params = {"limit": limit}
        if after_id is not None:
            params["after_id"] = after_id
        if category:
            params["category"] = category
        if search:
            params["pattern"] = f"%{search}%"
        if skip:
            params["skip"] = skip
        return list((await conn.execute(stmt, params)).all())
    
    async def lock_for_order(self, db: AsyncSession, product_ids: List[int]) -> Dict[int, Product]:
        """
        下單用：依 id 順序鎖定商品列並取得最新的價格 / 庫存 / 上架狀態。

        ORDER BY id + FOR UPDATE：PostgreSQL 依排序後的順序逐列上鎖，所有下單交易（以及逾時取消 job）
        都以相同順序取鎖，多商品訂單之間不會 deadlock。
        鎖定後讀到的庫存即為權威值：在本交易 commit 前沒有其他交易能修改這些列，
        後續的檢查不再是「可能過時的 fast-fail」。

        以 Core 取 rows（經 session 的連線，同一筆交易），再建成 transient Product（不加入 session）：
        可購買判斷（Product.unavailable_reason）與回應都直接用它們，不經過 ORM 查詢與 identity map。
        經 session.execute 的 ORM 查詢每次 0.78 ms CPU，Core + transient 0.40 ms（報告 §7.32）。
        """
        conn = await db.connection()
        result = await conn.execute(_LOCK_FOR_ORDER_STMT, {"ids": list(product_ids)})
        return {row.id: Product(**row._mapping) for row in result}

    async def decrease_stock_bulk(self, db: AsyncSession, quantities: Dict[int, int]) -> Dict[int, int]:
        """
        一條 UPDATE … FROM unnest(…) 扣減多個商品的庫存，回傳 {product_id: 扣減後庫存}。
        呼叫前應已以 lock_for_order 依序鎖定這些商品（UPDATE 本身無法保證上鎖順序）。

        WHERE 以 Product.can_fulfill(qty)（可購買且庫存足夠）為條件：即使呼叫端漏了檢查也不會超賣、
        也不會賣出下架商品；回傳筆數少於商品數代表有商品不可購買或不存在，呼叫端必須 rollback。
        """
        conn = await db.connection()  # Core 直接在連線上執行（同一筆交易），略過 session 的 ORM 執行層
        result = await conn.execute(_DECREASE_STOCK_STMT, _stock_params(quantities))
        remaining = {row[0]: row[1] for row in result.all()}
        mark_products_changed(db, remaining)
        return remaining

    async def increase_stock_bulk(self, db: AsyncSession, quantities: Dict[int, int]) -> None:
        """
        一次歸還多個商品的庫存（取消訂單）：2 條 SQL。
        先依 id 排序鎖定商品列，與下單扣庫存（lock_for_order）、逾時取消的上鎖順序一致，
        避免與同時進行的下單互相 deadlock；再以一條 UPDATE … FROM unnest(…) 歸還。
        """
        if not quantities:
            return
        ids = sorted(quantities)
        conn = await db.connection()
        await conn.execute(_LOCK_IDS_STMT, {"ids": ids})
        await conn.execute(_INCREASE_STOCK_STMT, _stock_params(quantities))
        mark_products_changed(db, ids)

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
        mark_products_changed(db, [product_id])


product_repo = ProductRepository()
