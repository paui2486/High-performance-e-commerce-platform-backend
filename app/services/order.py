from datetime import timedelta
from decimal import Decimal
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value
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
        """
        從購物車建立訂單。固定 5 條 SQL，與商品種類數無關（原本 10 + N 條）：
          1. DELETE cart_items … USING products … RETURNING   讀取 + 鎖定 + 移除上架中的購物車項目
          2. SELECT products … ORDER BY id FOR UPDATE   依序鎖商品，取得權威的價格 / 庫存
          3. UPDATE products … FROM (VALUES …)      一次扣完所有庫存
          4. INSERT orders … RETURNING
          5. INSERT order_items … RETURNING
        下架商品不會進入訂單，留在購物車（與 GET /cart/ 的 available=false、total_amount 一致）。
        任何檢查失敗都拋 HTTPException，get_db 會 rollback 整筆交易（購物車、庫存都恢復）。
        """
        cart = await cart_repo.take_cart_items(db, user_id)
        if not cart:
            # 失敗路徑才多查一次，區分「空購物車」與「只剩下架商品」
            has_items = await cart_repo.has_items(db, user_id)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No available items in cart" if has_items else "Cart is empty"
            )

        quantities = dict(cart)  # (user_id, product_id) 唯一，不會重複
        products = await product_repo.lock_for_order(db, list(quantities))

        total_amount = Decimal('0.00')
        order_items_data = []
        for product_id, quantity in sorted(quantities.items()):
            product = products.get(product_id)
            # 步驟 1 只取出上架商品；這裡仍不可用代表兩步之間剛好被下架（或刪除），rollback 後購物車會標示它
            if product is None or not product.is_active:
                name = product.name if product else f"#{product_id}"
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Product '{name}' is no longer available"
                )
            # 商品列已鎖定：這裡讀到的庫存在 commit 前不會被其他交易改變，檢查結果即為最終結果
            if product.stock_quantity < quantity:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Insufficient stock for product '{product.name}'"
                )
            item_total = product.price * quantity
            total_amount += item_total
            order_items_data.append({
                "product_id": product_id,
                "quantity": quantity,
                "unit_price": product.price,
                "total_price": item_total,
            })

        remaining = await product_repo.decrease_stock_bulk(db, quantities)
        if len(remaining) != len(quantities):
            # 已在鎖內檢查過，正常不會發生；保留作為防止超賣的最後一道檢查
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Stock changed while placing the order, please retry"
            )
        for product_id, stock in remaining.items():
            # 回應中的商品庫存反映扣減後的值（UPDATE 以 Core 執行，不會更新 ORM 物件）
            set_committed_value(products[product_id], "stock_quantity", stock)

        order_data = {
            "buyer_id": user_id,
            "total_amount": total_amount,
            "status": OrderStatus.PENDING,
            "payment_status": PaymentStatus.PENDING,
            "shipping_address": order_in.shipping_address,
            "notes": order_in.notes
        }
        return await order_repo.create_order_with_items(db, order_data, order_items_data, products)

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
