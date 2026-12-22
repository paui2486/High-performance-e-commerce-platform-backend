from datetime import timedelta
from typing import Dict, List, Optional, Tuple
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, select, desc, text, update
from sqlalchemy.orm import selectinload
from app.models.order import Checkout, Order, OrderItem, OrderStatus, PaymentStatus
from app.config import get_settings
from app.models.product import Product
from app.schemas.order import Checkout as CheckoutSchema
from app.repositories.base import BaseRepository
from app.repositories.product import product_repo
import uuid


# 結帳建立 checkout + 各賣家訂單 + 明細：一條 SQL（data-modifying CTE），3 次 INSERT 在同一個敘述完成。
# - 陣列參數（unnest）讓不論幾個賣家 / 幾項商品都是同一條已快取的 SQL（報告 §7.30 的原則）。
# - WITH ORDINALITY + ORDER BY ord：id 依呼叫端給的順序（賣家、product_id）配發。
# - 明細以 seller_id 對到自己的訂單（每個賣家一筆訂單，seller_id 在 o 中唯一）。
# - 最後的 SELECT 讀的是三個 INSERT 的 RETURNING（同一個敘述內，CTE 的輸出是唯一看得到新列的方式）。
_CREATE_CHECKOUT_SQL = text("""
WITH c AS (
    INSERT INTO checkouts (checkout_number, buyer_id, total_amount, shipping_address, notes, idempotency_key)
    VALUES (:checkout_number, :buyer_id, :checkout_total, :shipping_address, :notes, :idempotency_key)
    RETURNING id, created_at
), o AS (
    INSERT INTO orders (order_number, total_amount, status, payment_status, shipping_address, notes,
                        buyer_id, checkout_id, seller_id)
    SELECT v.order_number, v.total_amount, v.status, v.payment_status, :shipping_address, :notes,
           :buyer_id, c.id, v.seller_id
    FROM c, unnest(CAST(:o_numbers AS varchar[]), CAST(:o_totals AS numeric[]), CAST(:o_sellers AS int[]),
                   CAST(:o_statuses AS orderstatus[]), CAST(:o_payments AS paymentstatus[]))
            WITH ORDINALITY AS v(order_number, total_amount, seller_id, status, payment_status, ord)
    ORDER BY v.ord
    RETURNING id, order_number, seller_id, created_at, updated_at
), i AS (
    INSERT INTO order_items (order_id, product_id, quantity, unit_price, total_price)
    SELECT o.id, v.product_id, v.quantity, v.unit_price, v.total_price
    FROM unnest(CAST(:i_sellers AS int[]), CAST(:i_products AS int[]), CAST(:i_qtys AS int[]),
                CAST(:i_prices AS numeric[]), CAST(:i_totals AS numeric[]))
            WITH ORDINALITY AS v(seller_id, product_id, quantity, unit_price, total_price, ord)
    JOIN o USING (seller_id)
    ORDER BY v.ord
    RETURNING id, order_id, product_id, quantity, unit_price, total_price
)
SELECT c.id AS checkout_id, c.created_at AS checkout_created_at,
       o.id AS order_id, o.order_number, o.seller_id, o.created_at, o.updated_at,
       i.id AS item_id, i.product_id, i.quantity, i.unit_price, i.total_price
FROM i JOIN o ON o.id = i.order_id CROSS JOIN c
ORDER BY o.id, i.id
""")


class OrderRepository(BaseRepository[Order]):
    def __init__(self):
        super().__init__(Order)
    
    async def create_checkout_with_orders(
        self,
        db: AsyncSession,
        checkout_data: dict,
        orders_data: List[Tuple[dict, List[dict]]],
        products: Dict[int, Product],
    ) -> CheckoutSchema:
        """
        建立 checkout、各賣家的訂單與明細：**一條 SQL**（_CREATE_CHECKOUT_SQL），與賣家數、商品數無關，
        回傳回應用的 Checkout schema（不建 ORM 物件）。

        - 原本以 ORM（Checkout → orders → order_items）flush：3 條 INSERT、3 次 DB 來回，
          unit of work 與 ORM 物件建立的 CPU 約 2.1–2.5 ms；改為 CTE 一條 SQL 後約 0.5 ms（報告 §7.32）。
        - orders_data 依賣家排序、items 依 product_id 排序（呼叫端保證），id 依此順序配發，
          回應中訂單依 id、明細依 id 排列，與 GET /orders/checkouts/{id} 相同。
        - products：呼叫端已鎖定的商品（庫存已更新為扣減後的值），直接放進回應，不必再 SELECT。
        """
        sellers, o_numbers, o_totals, o_statuses, o_payments = [], [], [], [], []
        i_sellers, i_products, i_qtys, i_prices, i_totals = [], [], [], [], []
        for order_data, items_data in orders_data:
            seller_id = order_data["seller_id"]
            sellers.append(seller_id)
            o_numbers.append(f"ORD-{uuid.uuid4().hex[:12].upper()}")
            o_totals.append(order_data["total_amount"])
            o_statuses.append(order_data["status"].name)       # PostgreSQL enum 的 label 是成員名稱（PENDING）
            o_payments.append(order_data["payment_status"].name)
            for item in items_data:
                i_sellers.append(seller_id)
                i_products.append(item["product_id"])
                i_qtys.append(item["quantity"])
                i_prices.append(item["unit_price"])
                i_totals.append(item["total_price"])
        checkout_number = f"CHK-{uuid.uuid4().hex[:12].upper()}"
        conn = await db.connection()
        rows = (await conn.execute(_CREATE_CHECKOUT_SQL, {
            "checkout_number": checkout_number,
            "buyer_id": checkout_data["buyer_id"],
            "checkout_total": checkout_data["total_amount"],
            "shipping_address": checkout_data["shipping_address"],
            "notes": checkout_data["notes"],
            "idempotency_key": checkout_data["idempotency_key"],
            "o_numbers": o_numbers, "o_totals": o_totals, "o_sellers": sellers,
            "o_statuses": o_statuses, "o_payments": o_payments,
            "i_sellers": i_sellers, "i_products": i_products, "i_qtys": i_qtys,
            "i_prices": i_prices, "i_totals": i_totals,
        })).all()
        if len(rows) != len(i_products):
            # 每個明細都必須對到自己賣家的訂單（JOIN o USING (seller_id)）；正常不會發生
            raise RuntimeError(f"checkout insert returned {len(rows)} rows for {len(i_products)} items")

        timeout = timedelta(minutes=get_settings().ORDER_PAYMENT_TIMEOUT_MINUTES)
        first = rows[0]
        order_data_by_seller = {od["seller_id"]: od for od, _ in orders_data}
        orders, by_order = [], {}
        for row in rows:
            entry = by_order.get(row.order_id)
            if entry is None:
                od = order_data_by_seller[row.seller_id]
                entry = {
                    "id": row.order_id,
                    "order_number": row.order_number,
                    "total_amount": od["total_amount"],
                    "status": od["status"],
                    "payment_status": od["payment_status"],
                    "shipping_address": od["shipping_address"],
                    "notes": od["notes"],
                    "buyer_id": od["buyer_id"],
                    "checkout_id": first.checkout_id,
                    "seller_id": row.seller_id,
                    "flash_sale_id": None,
                    "created_at": row.created_at,
                    "updated_at": row.updated_at,
                    "payment_deadline": row.created_at + timeout,
                    "order_items": [],
                }
                by_order[row.order_id] = entry
                orders.append(entry)
            entry["order_items"].append({
                "id": row.item_id,
                "order_id": row.order_id,
                "product_id": row.product_id,
                "quantity": row.quantity,
                "unit_price": row.unit_price,
                "total_price": row.total_price,
                "product": products[row.product_id],
            })
        return CheckoutSchema.model_validate({
            "id": first.checkout_id,
            "checkout_number": checkout_number,
            "buyer_id": checkout_data["buyer_id"],
            "total_amount": checkout_data["total_amount"],
            "shipping_address": checkout_data["shipping_address"],
            "notes": checkout_data["notes"],
            "created_at": first.checkout_created_at,
            "payment_deadline": first.checkout_created_at + timeout,
            "orders": orders,
        })

    async def create_flash_orders(self, db: AsyncSession, sale, product, entries, key_prefix: str) -> Dict[int, Tuple[int, int]]:
        """
        秒殺建單（app/services/flash_sale.py 的 worker 呼叫）：每個搶到的買家一筆 checkout + 一筆訂單 + 一筆明細，
        整批只有 3 條 SQL（checkouts、orders、order_items 各一條多列 INSERT），與筆數無關。
        checkout.idempotency_key = key_prefix + reservation_id：同一筆搶購被重複處理時可辨識。
        回傳 {buyer_id: (order_id, checkout_id)}。
        """
        checkouts = []
        for e in entries:
            order = Order(
                order_number=f"ORD-{uuid.uuid4().hex[:12].upper()}",
                total_amount=sale.price,
                status=OrderStatus.PENDING,
                payment_status=PaymentStatus.PENDING,
                shipping_address=e.address,
                notes=e.notes,
                buyer_id=e.user_id,
                seller_id=sale.seller_id,
                flash_sale_id=sale.id,
            )
            order.order_items = [OrderItem(product_id=product.id, quantity=1,
                                           unit_price=sale.price, total_price=sale.price)]
            checkout = Checkout(
                checkout_number=f"CHK-{uuid.uuid4().hex[:12].upper()}",
                buyer_id=e.user_id,
                total_amount=sale.price,
                shipping_address=e.address,
                notes=e.notes,
                idempotency_key=key_prefix + e.rid,
            )
            checkout.orders = [order]
            checkouts.append(checkout)
        db.add_all(checkouts)
        await db.flush()
        return {c.buyer_id: (c.orders[0].id, c.id) for c in checkouts}

    def _checkout_query(self):
        return select(Checkout).options(
            selectinload(Checkout.orders).selectinload(Order.order_items).selectinload(OrderItem.product)
        ).execution_options(populate_existing=True)

    async def get_checkout_with_orders(self, db: AsyncSession, checkout_id: int) -> Optional[Checkout]:
        result = await db.execute(self._checkout_query().where(Checkout.id == checkout_id))
        return result.scalar_one_or_none()

    async def get_checkout_by_idempotency_key(
        self, db: AsyncSession, buyer_id: int, key: str
    ) -> Optional[Checkout]:
        """以 (buyer_id, idempotency_key) 找出先前的結帳（走 uq_checkouts_buyer_idempotency_key）。"""
        result = await db.execute(
            self._checkout_query().where(Checkout.buyer_id == buyer_id, Checkout.idempotency_key == key))
        return result.scalar_one_or_none()

    async def pay_checkout(
        self, db: AsyncSession, checkout_id: int, buyer_id: int, created_within: timedelta
    ) -> List[int]:
        """
        付款：同一筆 checkout 中仍待付款、未超過付款期限的訂單一起改為 PAID（一條 UPDATE），回傳被更新的訂單 id。

        每一列仍是 compare-and-set（WHERE status = PENDING）：買家剛好取消其中一個賣家的訂單、
        或逾時 job 剛好取消時，只有先取得列鎖的一方成功；已取消的訂單不會被付款，付款後才取消的會標記退款。
        """
        stmt = (
            update(Order)
            .where(
                Order.checkout_id == checkout_id,
                Order.buyer_id == buyer_id,
                Order.status == OrderStatus.PENDING,
                Order.created_at > func.now() - created_within,
            )
            .values(status=OrderStatus.PAID, payment_status=PaymentStatus.COMPLETED)
            .returning(Order.id)
            .execution_options(synchronize_session=False)
        )
        return list((await db.execute(stmt)).scalars().all())

    async def get_seller_orders(
        self, db: AsyncSession, seller_id: int, skip: int = 0, limit: int = 20
    ) -> List[Order]:
        """賣家的訂單（走 ix_orders_seller_id_created_at）。"""
        query = select(Order).options(
            selectinload(Order.order_items).selectinload(OrderItem.product)
        ).where(Order.seller_id == seller_id).order_by(desc(Order.created_at)).offset(skip).limit(limit)
        return list((await db.execute(query)).scalars().all())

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

    async def compare_and_set_status(
        self,
        db: AsyncSession,
        order_id: int,
        expected_status: OrderStatus,
        new_status: OrderStatus,
        new_payment_status: Optional[PaymentStatus] = None,
        created_within: Optional[timedelta] = None,
    ) -> bool:
        """
        原子性的狀態轉換：只有目前狀態仍是 expected_status 時才更新，成功回傳 True。

        避免 read-modify-write 競態，例如買家付款與賣家取消同時發生時，
        兩邊都讀到 PENDING，最後變成「狀態是已付款、庫存卻已被歸還」。

        created_within：只有在建立後這段時間內才允許轉換（付款期限）。
        以 DB 的 now() 判斷，與逾時掃描使用同一個時鐘，避免 app 與 DB 時鐘不一致造成邊界判定不同。
        """
        values = {"status": new_status}
        if new_payment_status is not None:
            values["payment_status"] = new_payment_status
        conditions = [Order.id == order_id, Order.status == expected_status]
        if created_within is not None:
            conditions.append(Order.created_at > func.now() - created_within)
        stmt = (
            update(Order)
            .where(*conditions)
            .values(**values)
            .returning(Order.id)
            .execution_options(synchronize_session=False)
        )
        return (await db.execute(stmt)).scalar_one_or_none() is not None

    async def expire_overdue_batch(
        self, db: AsyncSession, timeout: timedelta, batch_size: int
    ) -> List[int]:
        """
        取消一批逾時未付款的訂單並歸還庫存（呼叫端負責 commit）。回傳被取消的訂單 id。

        1. 以 FOR UPDATE SKIP LOCKED 認領逾時訂單並改為 CANCELLED（一條 UPDATE … WHERE id IN (子查詢)）。
           SKIP LOCKED：同時有多個 expirer、或買家正在付款（持有該列鎖）時直接跳過，不互相等待；
           狀態條件仍在 UPDATE 中，付款先成功的訂單不會被取消。
        2. 依 product_id 排序鎖定商品列（與下單扣庫存的順序一致，避免 deadlock），再一次歸還庫存。
        """
        overdue = (
            select(Order.id)
            .where(Order.status == OrderStatus.PENDING, Order.created_at < func.now() - timeout)
            .order_by(Order.created_at)
            .limit(batch_size)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        cancelled = (await db.execute(
            update(Order)
            .where(Order.id.in_(overdue), Order.status == OrderStatus.PENDING)
            .values(status=OrderStatus.CANCELLED, payment_status=PaymentStatus.FAILED, updated_at=func.now())
            .returning(Order.id)
            .execution_options(synchronize_session=False)
        )).scalars().all()
        if not cancelled:
            return []

        restock = (await db.execute(
            select(OrderItem.product_id, func.sum(OrderItem.quantity))
            .where(OrderItem.order_id.in_(cancelled))
            .group_by(OrderItem.product_id)
            .order_by(OrderItem.product_id)
        )).all()
        # 依 product_id 排序鎖定後一條 UPDATE 歸還（與取消訂單共用；原本每個商品一條 UPDATE）
        await product_repo.increase_stock_bulk(db, {pid: int(qty) for pid, qty in restock})
        return list(cancelled)

    async def count_overdue(self, db: AsyncSession, timeout: timedelta) -> int:
        """仍未處理的逾時訂單數（正常應為 0；持續大於 0 表示 expirer 跟不上或停擺）。"""
        return (await db.execute(
            select(func.count()).select_from(Order)
            .where(Order.status == OrderStatus.PENDING, Order.created_at < func.now() - timeout)
        )).scalar_one()


order_repo = OrderRepository()
