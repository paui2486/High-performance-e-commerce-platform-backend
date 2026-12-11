from datetime import timedelta
from decimal import Decimal
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import HTTPException, status
from app.repositories.order import order_repo
from app.repositories.cart import cart_repo
from app.repositories.product import product_repo
from app.models.order import OrderStatus, PaymentStatus
from app.models.user import UserRole
from app.config import get_settings
from app.observability.metrics import ORDER_TRANSITIONS
from app.schemas.order import Order, OrderCreate
from app.schemas.user import User


# 賣家 / 管理員可執行的狀態轉換（from → 允許的 to）
# 付款（PENDING → PAID）只能由買家經 /pay 完成，不在此表中。
STAFF_TRANSITIONS = {
    OrderStatus.PAID: {OrderStatus.PROCESSING, OrderStatus.CANCELLED},
    OrderStatus.PROCESSING: {OrderStatus.SHIPPED, OrderStatus.CANCELLED},
    OrderStatus.SHIPPED: {OrderStatus.DELIVERED},
    OrderStatus.PENDING: {OrderStatus.CANCELLED},
    # DELIVERED、CANCELLED 為終止狀態
}


def _not_found() -> HTTPException:
    # 無權限與不存在一律回 404，避免以遞增的 order id 探測訂單是否存在
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")


def _seller_ids(order) -> set:
    return {item.product.seller_id for item in order.order_items}


def can_view_order(order, user: User) -> bool:
    """買家：自己的訂單；賣家：含有自己商品的訂單；管理員：全部。"""
    if user.role == UserRole.ADMIN:
        return True
    if user.role == UserRole.SELLER:
        return user.id in _seller_ids(order)
    return order.buyer_id == user.id


class OrderService:
    @staticmethod
    async def create_order_from_cart(
        db: AsyncSession, 
        user_id: int, 
        order_in: OrderCreate
    ) -> Order:
        # 鎖住購物車列，避免下單期間並發加入的商品被一起清空（見 cart_repo.get_user_cart_items）
        cart_items = await cart_repo.get_user_cart_items(db, user_id, for_update=True)
        
        if not cart_items:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cart is empty"
            )
        
        total_amount = Decimal('0.00')
        order_items_data = []
        
        for cart_item in cart_items:
            product = cart_item.product
            
            if not product.is_active:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Product '{product.name}' is no longer available"
                )
            
            if product.stock_quantity < cart_item.quantity:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Insufficient stock for product '{product.name}'"
                )
            
            item_total = product.price * cart_item.quantity
            total_amount += item_total
            
            order_items_data.append({
                "product_id": cart_item.product_id,
                "quantity": cart_item.quantity,
                "unit_price": product.price,
                "total_price": item_total
            })
        
        order_data = {
            "buyer_id": user_id,
            "total_amount": total_amount,
            "status": OrderStatus.PENDING,
            "payment_status": PaymentStatus.PENDING,
            "shipping_address": order_in.shipping_address,
            "notes": order_in.notes
        }
        
        # 先扣庫存再建立訂單：上面的檢查只是 fast-fail，真正的把關在 decrease_stock。
        # 依 product_id 排序取得 row lock，避免多商品訂單之間互相 deadlock。
        # 任何一項扣減失敗即拋出例外，get_db 會 rollback 整筆交易（含已扣的其他商品）。
        for cart_item in sorted(cart_items, key=lambda c: c.product_id):
            ok = await product_repo.decrease_stock(db, cart_item.product_id, cart_item.quantity)
            if not ok:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Insufficient stock for product '{cart_item.product.name}'"
                )
        
        order = await order_repo.create_order_with_items(db, order_data, order_items_data)
        
        # 只刪除這張訂單用到的購物車列；下單期間並發加入的新商品留在購物車
        await cart_repo.clear_cart(db, user_id, item_ids=[c.id for c in cart_items])
        
        return await order_repo.get_order_with_items(db, order.id)
    
    @staticmethod
    async def simulate_payment(db: AsyncSession, order_id: int, user_id: int) -> Order:
        order = await order_repo.get_order_with_items(db, order_id)
        
        if not order or order.buyer_id != user_id:
            raise _not_found()
        
        paid = await order_repo.compare_and_set_status(
            db, order_id,
            expected_status=OrderStatus.PENDING,
            new_status=OrderStatus.PAID,
            new_payment_status=PaymentStatus.COMPLETED,
            # 付款期限以 DB 時間判斷，與逾時取消 job 同一個時鐘：
            # 期限一過，即使 job 尚未掃到這筆訂單，也不能再付款
            created_within=timedelta(minutes=get_settings().ORDER_PAYMENT_TIMEOUT_MINUTES),
        )
        if not paid:
            current = await order_repo.get_order_with_items(db, order_id)
            if current is not None and current.status == OrderStatus.PENDING:
                # 仍是 PENDING 卻更新失敗 → 已超過付款期限（等待逾時 job 取消並歸還庫存）
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Payment deadline has passed"
                )
            # 不是 PENDING（已付款、已取消／逾時取消，或剛好被同時取消）
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Order cannot be paid"
            )
        ORDER_TRANSITIONS.labels(OrderStatus.PENDING.value, OrderStatus.PAID.value).inc()
        
        return await order_repo.get_order_with_items(db, order_id)

    @staticmethod
    async def get_order_for_user(db: AsyncSession, order_id: int, user: User) -> Order:
        order = await order_repo.get_order_with_items(db, order_id)
        if not order or not can_view_order(order, user):
            raise _not_found()
        return order

    @staticmethod
    async def update_status_by_staff(
        db: AsyncSession,
        order_id: int,
        user: User,
        new_status: OrderStatus,
    ) -> Order:
        """
        賣家 / 管理員更新訂單狀態。

        - 賣家只能處理「所有商品都屬於自己」的訂單；含其他賣家商品的訂單回 403，需由管理員處理
          （目前一筆訂單可能跨多個賣家，資料模型尚未支援依賣家拆單出貨）。
        - 只允許 STAFF_TRANSITIONS 中的轉換，其餘回 409。
        - 取消時歸還庫存；若已付款，付款狀態改為 REFUNDED。
        """
        order = await order_repo.get_order_with_items(db, order_id)
        if not order or not can_view_order(order, user):
            raise _not_found()

        if user.role == UserRole.SELLER and _seller_ids(order) != {user.id}:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Order contains items from other sellers; only an admin can update it"
            )

        current = order.status
        if new_status not in STAFF_TRANSITIONS.get(current, set()):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Invalid status transition: {current.value} -> {new_status.value}"
            )

        new_payment_status = None
        if new_status == OrderStatus.CANCELLED and order.payment_status == PaymentStatus.COMPLETED:
            new_payment_status = PaymentStatus.REFUNDED

        changed = await order_repo.compare_and_set_status(
            db, order_id,
            expected_status=current,
            new_status=new_status,
            new_payment_status=new_payment_status,
        )
        if not changed:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Order was modified concurrently, please retry"
            )
        ORDER_TRANSITIONS.labels(current.value, new_status.value).inc()

        if new_status == OrderStatus.CANCELLED:
            for item in sorted(order.order_items, key=lambda i: i.product_id):
                await product_repo.increase_stock(db, item.product_id, item.quantity)

        return await order_repo.get_order_with_items(db, order_id)


order_service = OrderService()
