from datetime import timedelta
from typing import Dict, List, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, select, desc, update
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import set_committed_value
from app.models.order import Order, OrderItem, OrderStatus, PaymentStatus
from app.models.product import Product
from app.repositories.base import BaseRepository
from app.services.product_cache import mark_products_changed
import uuid


class OrderRepository(BaseRepository[Order]):
    def __init__(self):
        super().__init__(Order)
    
    async def create_order_with_items(
        self,
        db: AsyncSession,
        order_data: dict,
        order_items_data: List[dict],
        products: Dict[int, Product],
    ) -> Order:
        """
        建立訂單與明細：2 條 SQL（INSERT orders RETURNING、INSERT order_items RETURNING）。

        - SQLAlchemy 2.0 在 PostgreSQL 上以 RETURNING 取回 id 與 server default（created_at 等），
          不需要 refresh；明細以 insertmanyvalues 合併為一條 INSERT。
        - products：呼叫端已鎖定並載入的商品。直接掛到明細上（set_committed_value 不觸發 SQL 或 backref），
          回應所需的資料都在記憶體中，不必再 SELECT 整張訂單。
        原本：INSERT → refresh → INSERT 明細 → refresh → 重新 SELECT 訂單 + 明細 + 商品（7 條）。
        """
        order = Order(order_number=f"ORD-{uuid.uuid4().hex[:12].upper()}", **order_data)
        items = [OrderItem(**data) for data in order_items_data]
        order.order_items = items
        db.add(order)
        await db.flush()
        for item in items:
            set_committed_value(item, "product", products[item.product_id])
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
    
    async def get_by_idempotency_key(
        self, db: AsyncSession, buyer_id: int, key: str
    ) -> Optional[Order]:
        """以 (buyer_id, idempotency_key) 找出先前建立的訂單（走 uq_orders_buyer_idempotency_key）。"""
        query = select(Order).options(
            selectinload(Order.order_items).selectinload(OrderItem.product)
        ).where(Order.buyer_id == buyer_id, Order.idempotency_key == key
        ).execution_options(populate_existing=True)
        result = await db.execute(query)
        return result.scalar_one_or_none()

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
