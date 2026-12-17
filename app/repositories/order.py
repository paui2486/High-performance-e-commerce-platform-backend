from datetime import timedelta
from typing import Dict, List, Optional, Tuple
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, select, desc, update
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import set_committed_value
from app.models.order import Checkout, Order, OrderItem, OrderStatus, PaymentStatus
from app.models.product import Product
from app.repositories.base import BaseRepository
from app.services.product_cache import mark_products_changed
import uuid


class OrderRepository(BaseRepository[Order]):
    def __init__(self):
        super().__init__(Order)
    
    async def create_checkout_with_orders(
        self,
        db: AsyncSession,
        checkout_data: dict,
        orders_data: List[Tuple[dict, List[dict]]],
        products: Dict[int, Product],
    ) -> Checkout:
        """
        建立 checkout、各賣家的訂單與明細：3 條 SQL，與賣家數、商品數無關
        （INSERT checkouts RETURNING、INSERT orders … VALUES (…), (…) RETURNING、INSERT order_items 同上）。

        - SQLAlchemy 2.0 在 PostgreSQL 上以 RETURNING 取回 id 與 server default，多筆以 insertmanyvalues
          合併成一條 INSERT，不需要 refresh。
        - products：呼叫端已鎖定並載入的商品。直接掛到明細上（set_committed_value 不觸發 SQL 或 backref），
          回應所需的資料都在記憶體中，不必再 SELECT。
        """
        checkout = Checkout(checkout_number=f"CHK-{uuid.uuid4().hex[:12].upper()}", **checkout_data)
        orders, all_items = [], []
        for order_data, items_data in orders_data:
            order = Order(order_number=f"ORD-{uuid.uuid4().hex[:12].upper()}", **order_data)
            items = [OrderItem(**data) for data in items_data]
            order.order_items = items
            orders.append(order)
            all_items.extend(items)
        checkout.orders = orders
        db.add(checkout)
        await db.flush()
        for item in all_items:
            set_committed_value(item, "product", products[item.product_id])
        return checkout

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
        product_ids = [pid for pid, _ in restock]
        # ORDER BY + FOR UPDATE：PostgreSQL 依排序後的順序逐列上鎖
        await db.execute(
            select(Product.id).where(Product.id.in_(product_ids)).order_by(Product.id).with_for_update()
        )
        for product_id, quantity in restock:
            await db.execute(
                update(Product)
                .where(Product.id == product_id)
                .values(stock_quantity=Product.stock_quantity + quantity)
                .execution_options(synchronize_session=False)
            )
        mark_products_changed(db, product_ids)
        return list(cancelled)

    async def count_overdue(self, db: AsyncSession, timeout: timedelta) -> int:
        """仍未處理的逾時訂單數（正常應為 0；持續大於 0 表示 expirer 跟不上或停擺）。"""
        return (await db.execute(
            select(func.count()).select_from(Order)
            .where(Order.status == OrderStatus.PENDING, Order.created_at < func.now() - timeout)
        )).scalar_one()


order_repo = OrderRepository()
