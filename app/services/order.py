import logging
from datetime import timedelta
from decimal import Decimal
from collections import defaultdict
from typing import Optional, Tuple
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value
from fastapi import HTTPException, status
from app.repositories.order import order_repo
from app.repositories.cart import cart_repo
from app.repositories.product import product_repo
from app.models.order import OrderStatus, PaymentStatus
from app.models.product import UNAVAILABLE_INACTIVE, UNAVAILABLE_INSUFFICIENT_STOCK
from app.models.user import UserRole
from app.config import get_settings
from app.observability.metrics import CHECKOUT_SPLIT, IDEMPOTENT_REPLAYS, ORDER_TRANSITIONS
from app.schemas.order import Checkout, Order, OrderCreate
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

# 買家可自行取消的狀態：賣家開始處理（processing）之後，需聯絡賣家或管理員
BUYER_CANCELLABLE = {OrderStatus.PENDING, OrderStatus.PAID}

logger = logging.getLogger(__name__)


def _not_found() -> HTTPException:
    # 無權限與不存在一律回 404，避免以遞增的 order id 探測訂單是否存在
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")


def _seller_ids(order) -> set:
    return {item.product.seller_id for item in order.order_items}


def can_view_order(order, user: User) -> bool:
    """
    買家：自己的訂單；賣家：自己的訂單（orders.seller_id）；管理員：全部。
    拆單上線前的跨賣家舊訂單（seller_id 為 NULL）：含有該賣家商品即可查看，但只有管理員能修改。
    """
    if user.role == UserRole.ADMIN:
        return True
    if user.role == UserRole.SELLER:
        if order.seller_id is not None:
            return order.seller_id == user.id
        return user.id in _seller_ids(order)
    return order.buyer_id == user.id


def _check_same_request(checkout, order_in: OrderCreate) -> None:
    # 同一個 key 只能代表同一個請求；內容不同代表 client 重用了 key，不能回傳別筆結帳
    if checkout.shipping_address != order_in.shipping_address or checkout.notes != order_in.notes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Idempotency-Key was already used with a different request"
        )


class OrderService:
    @staticmethod
    async def place_order(
        db: AsyncSession,
        user_id: int,
        order_in: OrderCreate,
        idempotency_key: Optional[str] = None,
    ) -> Tuple[Checkout, bool]:
        """
        結帳入口，回傳 (checkout, 是否為重送)。購物車含多個賣家時，checkout 內有多筆訂單（每個賣家一筆）。

        帶 Idempotency-Key 時，同一買家同一個 key 只會建立一筆 checkout；重送回傳第一次建立的結果（目前狀態）。
        key 與 checkout、訂單在同一筆交易寫入（checkouts.idempotency_key + 唯一索引），沒有「已 commit、key 卻沒記錄」的空窗。

        - 依序重送：先以 key 查詢，找到就直接回傳（+1 條 SQL，只在帶 key 時）。
        - 並發重送：兩個請求都查不到，後到者會卡在購物車列鎖上；先到者 commit 後，
          後到者取不到購物車項目（400 Cart is empty）或寫入時撞到唯一索引。
          這兩種失敗都先 rollback，再以 key 查一次：找到就回傳那筆 checkout，否則照原錯誤回應。
        """
        if idempotency_key is None:
            return await OrderService.create_order_from_cart(db, user_id, order_in), False

        existing = await order_repo.get_checkout_by_idempotency_key(db, user_id, idempotency_key)
        if existing is not None:
            _check_same_request(existing, order_in)
            IDEMPOTENT_REPLAYS.labels("sequential").inc()
            return existing, True

        try:
            checkout = await OrderService.create_order_from_cart(
                db, user_id, order_in, idempotency_key=idempotency_key)
        except (HTTPException, IntegrityError) as exc:
            # 失敗的交易可能已扣庫存或刪購物車：必須先 rollback，才能在新交易中查詢並安全地回傳 200
            await db.rollback()
            existing = await order_repo.get_checkout_by_idempotency_key(db, user_id, idempotency_key)
            if existing is None:
                raise
            _check_same_request(existing, order_in)
            IDEMPOTENT_REPLAYS.labels("concurrent").inc()
            logger.info("Idempotent replay after concurrent request: checkout_id=%s (%s)",
                        existing.id, type(exc).__name__)
            return existing, True
        return checkout, False

    @staticmethod
    async def create_order_from_cart(
        db: AsyncSession,
        user_id: int,
        order_in: OrderCreate,
        idempotency_key: Optional[str] = None,
    ) -> Checkout:
        """
        從購物車結帳，依賣家拆成多筆訂單。固定 6 條 SQL，與商品種類數、賣家數無關：
          1. DELETE cart_items … USING products … RETURNING   讀取 + 鎖定 + 移除上架中的購物車項目
          2. SELECT products … ORDER BY id FOR UPDATE   依序鎖商品，取得權威的價格 / 庫存 / 賣家
          3. UPDATE products … FROM (VALUES …)      一次扣完所有庫存
          4. INSERT checkouts … RETURNING
          5. INSERT orders … RETURNING               每個賣家一筆，合併成一條多列 INSERT
          6. INSERT order_items … RETURNING
        下架商品不會進入訂單，留在購物車（與 GET /cart/ 的 available=false、total_amount 一致）。
        任何檢查失敗都拋 HTTPException，get_db 會 rollback 整筆交易（購物車、庫存都恢復）：
        一個賣家的商品庫存不足，整筆結帳都不成立，不會只成立部分賣家的訂單。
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

        items_by_seller = defaultdict(list)
        for product_id, quantity in sorted(quantities.items()):
            product = products.get(product_id)
            # 與購物車顯示共用同一個判斷（Product.unavailable_reason）。
            # 商品列已鎖定：讀到的狀態與庫存在 commit 前不會被其他交易改變，檢查結果即為最終結果。
            reason = UNAVAILABLE_INACTIVE if product is None else product.unavailable_reason(quantity)
            # 步驟 1 只取出可購買的商品；這裡仍不可購買代表兩步之間剛好被下架（或刪除），rollback 後購物車會標示它
            if reason == UNAVAILABLE_INACTIVE:
                name = product.name if product else f"#{product_id}"
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Product '{name}' is no longer available"
                )
            if reason == UNAVAILABLE_INSUFFICIENT_STOCK:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Insufficient stock for product '{product.name}'"
                )
            items_by_seller[product.seller_id].append({
                "product_id": product_id,
                "quantity": quantity,
                "unit_price": product.price,
                "total_price": product.price * quantity,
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

        orders_data = []
        for seller_id in sorted(items_by_seller):
            items = items_by_seller[seller_id]
            orders_data.append(({
                "buyer_id": user_id,
                "seller_id": seller_id,
                "total_amount": sum((i["total_price"] for i in items), Decimal("0.00")),
                "status": OrderStatus.PENDING,
                "payment_status": PaymentStatus.PENDING,
                "shipping_address": order_in.shipping_address,
                "notes": order_in.notes,
            }, items))
        checkout_data = {
            "buyer_id": user_id,
            "total_amount": sum((o["total_amount"] for o, _ in orders_data), Decimal("0.00")),
            "shipping_address": order_in.shipping_address,
            "notes": order_in.notes,
            "idempotency_key": idempotency_key,
        }
        if len(orders_data) > 1:
            CHECKOUT_SPLIT.inc()
        return await order_repo.create_checkout_with_orders(db, checkout_data, orders_data, products)

    @staticmethod
    async def _pay_checkout(db: AsyncSession, checkout_id: int, user_id: int) -> list:
        """付整筆 checkout（仍待付款的訂單）；全部都不能付時回 400。"""
        paid = await order_repo.pay_checkout(
            db, checkout_id, user_id,
            # 付款期限以 DB 時間判斷，與逾時取消 job 同一個時鐘：
            # 期限一過，即使 job 尚未掃到這筆訂單，也不能再付款
            created_within=timedelta(minutes=get_settings().ORDER_PAYMENT_TIMEOUT_MINUTES),
        )
        if not paid:
            checkout = await order_repo.get_checkout_with_orders(db, checkout_id)
            if checkout is not None and any(o.status == OrderStatus.PENDING for o in checkout.orders):
                # 仍有 PENDING 卻更新失敗 → 已超過付款期限（等待逾時 job 取消並歸還庫存）
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Payment deadline has passed"
                )
            # 都不是 PENDING（已付款、已取消／逾時取消，或剛好被同時取消）
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Order cannot be paid"
            )
        ORDER_TRANSITIONS.labels(OrderStatus.PENDING.value, OrderStatus.PAID.value).inc(len(paid))
        return paid

    @staticmethod
    async def simulate_payment(db: AsyncSession, order_id: int, user_id: int) -> Order:
        """
        以訂單付款：一次付清同一筆 checkout 中所有待付款的訂單（買家結帳時只付一次錢）。
        這筆訂單本身必須仍待付款，否則 400（與拆單前的行為相同）。
        """
        order = await order_repo.get_order_with_items(db, order_id)
        if not order or order.buyer_id != user_id:
            raise _not_found()
        if order.status != OrderStatus.PENDING:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Order cannot be paid")

        paid = await OrderService._pay_checkout(db, order.checkout_id, user_id)
        if order_id not in paid:
            # 這筆剛好被同時取消（其他訂單已付款，取消的那筆不收款）
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Order cannot be paid")
        return await order_repo.get_order_with_items(db, order_id)

    @staticmethod
    async def get_checkout_for_buyer(db: AsyncSession, checkout_id: int, user_id: int) -> Checkout:
        checkout = await order_repo.get_checkout_with_orders(db, checkout_id)
        if not checkout or checkout.buyer_id != user_id:
            raise _not_found()
        return checkout

    @staticmethod
    async def pay_checkout(db: AsyncSession, checkout_id: int, user_id: int) -> Checkout:
        """付整筆 checkout：其中已被買家取消的賣家訂單不收款，其餘一起改為已付款。"""
        await OrderService.get_checkout_for_buyer(db, checkout_id, user_id)
        await OrderService._pay_checkout(db, checkout_id, user_id)
        return await order_repo.get_checkout_with_orders(db, checkout_id)

    @staticmethod
    async def cancel_by_buyer(db: AsyncSession, order_id: int, user_id: int) -> Order:
        """
        買家取消自己的訂單。

        - 待付款（pending）→ cancelled；已付款（paid）→ cancelled，付款狀態改為 refunded（模擬退款）。
        - 賣家已開始處理（processing 之後）或已取消 → 409。
        - 以 compare-and-set 更新狀態：與付款、逾時取消、賣家操作同時發生時，只有一方成功，
          庫存只會歸還一次；狀態剛好被別人改掉時回 409，client 重新整理後再決定。
        """
        order = await order_repo.get_order_with_items(db, order_id)
        if not order or order.buyer_id != user_id:
            raise _not_found()

        current = order.status
        if current == OrderStatus.CANCELLED:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Order is already cancelled")
        if current not in BUYER_CANCELLABLE:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Order cannot be cancelled in status '{current.value}'; please contact the seller"
            )

        new_payment_status = None
        if current == OrderStatus.PAID and order.payment_status == PaymentStatus.COMPLETED:
            new_payment_status = PaymentStatus.REFUNDED

        changed = await order_repo.compare_and_set_status(
            db, order_id,
            expected_status=current,
            new_status=OrderStatus.CANCELLED,
            new_payment_status=new_payment_status,
        )
        if not changed:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Order was modified concurrently, please retry"
            )
        ORDER_TRANSITIONS.labels(current.value, OrderStatus.CANCELLED.value).inc()

        quantities = {}
        for item in order.order_items:
            quantities[item.product_id] = quantities.get(item.product_id, 0) + item.quantity
        await product_repo.increase_stock_bulk(db, quantities)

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

        - 賣家只能處理自己的訂單（orders.seller_id）。結帳時已依賣家拆單，每筆訂單只屬於一個賣家；
          只有拆單上線前的跨賣家舊訂單（seller_id 為 NULL）回 403，需由管理員處理。
        - 只允許 STAFF_TRANSITIONS 中的轉換，其餘回 409。
        - 取消時歸還庫存；若已付款，付款狀態改為 REFUNDED。
        """
        order = await order_repo.get_order_with_items(db, order_id)
        if not order or not can_view_order(order, user):
            raise _not_found()

        if user.role == UserRole.SELLER and order.seller_id != user.id:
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
