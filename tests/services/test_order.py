import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from datetime import timedelta
from decimal import Decimal
from fastapi import HTTPException
from app.models.product import Product as ProductModel
from app.services.order import OrderService, OrderStatus, PaymentStatus

# Mock data
class MockProduct:
    def __init__(self, id, name, price, stock, is_active=True):
        self.id = id
        self.name = name
        self.price = Decimal(str(price))
        self.stock_quantity = stock
        self.is_active = is_active

class MockCartItem:
    _next_id = 1

    def __init__(self, product, quantity):
        self.id = MockCartItem._next_id
        MockCartItem._next_id += 1
        self.product = product
        self.product_id = product.id
        self.quantity = quantity

class MockOrder:
    def __init__(self, id, buyer_id, total_amount, status, payment_status, checkout_id=7):
        self.id = id
        self.checkout_id = checkout_id
        self.buyer_id = buyer_id
        self.total_amount = total_amount
        self.status = status
        self.payment_status = payment_status

class MockOrderCreate:
    def __init__(self, shipping_address, notes=None):
        self.shipping_address = shipping_address
        self.notes = notes

@pytest.fixture
def db_session():
    return AsyncMock()

def _product(id, name, price, stock, is_active=True, seller_id=9):
    # 真正的 ORM 物件（transient）：service 會以 set_committed_value 回寫扣減後的庫存
    return ProductModel(id=id, name=name, price=Decimal(str(price)), stock_quantity=stock,
                        is_active=is_active, seller_id=seller_id)


def _patch_create(cart, products, remaining=None, order=None):
    """patch 下單用到的 4 個 repository 方法，回傳 mock 以便檢查呼叫。"""
    remaining = remaining if remaining is not None else {
        pid: products[pid].stock_quantity - q for pid, q in cart if pid in products}
    return (
        patch("app.repositories.cart.cart_repo.take_cart_items", new_callable=AsyncMock, return_value=cart),
        patch("app.repositories.product.product_repo.lock_for_order", new_callable=AsyncMock, return_value=products),
        patch("app.repositories.product.product_repo.decrease_stock_bulk", new_callable=AsyncMock, return_value=remaining),
        patch("app.repositories.order.order_repo.create_checkout_with_orders", new_callable=AsyncMock, return_value=order or MagicMock()),
    )


def _patch_has_items(value):
    return patch("app.repositories.cart.cart_repo.has_items", new_callable=AsyncMock, return_value=value)


@pytest.mark.asyncio
async def test_create_order_from_cart_empty(db_session):
    t, l, d, c = _patch_create([], {})
    with t, l as lock, d as dec, c as create, _patch_has_items(False):
        with pytest.raises(HTTPException) as exc:
            await OrderService.create_order_from_cart(db_session, 1, MockOrderCreate("Test Address"))
    assert exc.value.status_code == 400
    assert exc.value.detail == "Cart is empty"
    lock.assert_not_awaited(); dec.assert_not_awaited(); create.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_order_from_cart_only_inactive_items(db_session):
    """購物車只剩下架商品（take_cart_items 不取出它們）→ 400，與空購物車區分。"""
    t, l, d, c = _patch_create([], {})
    with t, l as lock, d, c as create, _patch_has_items(True):
        with pytest.raises(HTTPException) as exc:
            await OrderService.create_order_from_cart(db_session, 1, MockOrderCreate("Test Address"))
    assert exc.value.status_code == 400
    assert exc.value.detail == "No available items in cart"
    lock.assert_not_awaited(); create.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_order_from_cart_product_deactivated_after_take(db_session):
    """取出購物車與鎖定商品之間剛好被下架 → 400 並 rollback（購物車恢復，之後會標示 unavailable）。"""
    t, l, d, c = _patch_create([(1, 1)], {1: _product(1, "Test Product", 10.0, 10, is_active=False)})
    with t, l, d as dec, c as create:
        with pytest.raises(HTTPException) as exc:
            await OrderService.create_order_from_cart(db_session, 1, MockOrderCreate("Test Address"))
    assert exc.value.status_code == 400
    assert "no longer available" in exc.value.detail
    dec.assert_not_awaited(); create.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_order_from_cart_deleted_product(db_session):
    t, l, d, c = _patch_create([(1, 1), (42, 1)], {1: _product(1, "P1", 10.0, 10)})
    with t, l, d, c:
        with pytest.raises(HTTPException) as exc:
            await OrderService.create_order_from_cart(db_session, 1, MockOrderCreate("Test Address"))
    assert exc.value.status_code == 400
    assert "#42" in exc.value.detail


@pytest.mark.asyncio
async def test_create_order_from_cart_insufficient_stock(db_session):
    t, l, d, c = _patch_create([(1, 10)], {1: _product(1, "Test Product", 10.0, 5)})
    with t, l, d as dec, c as create:
        with pytest.raises(HTTPException) as exc:
            await OrderService.create_order_from_cart(db_session, 1, MockOrderCreate("Test Address"))
    assert exc.value.status_code == 400
    assert "Insufficient stock" in exc.value.detail
    dec.assert_not_awaited(); create.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_order_from_cart_success(db_session):
    p1, p2 = _product(1, "P1", 100.0, 10), _product(2, "P2", 200.0, 5)
    products = {1: p1, 2: p2}
    cart = [(2, 1), (1, 2)]          # 購物車順序刻意不排序
    order = MagicMock()
    t, l, d, c = _patch_create(cart, products, order=order)
    with t as take, l as lock, d as dec, c as create:
        result = await OrderService.create_order_from_cart(db_session, 1, MockOrderCreate("Test Address", "Note"))

    assert result is order
    take.assert_awaited_once_with(db_session, 1)
    assert sorted(lock.await_args.args[1]) == [1, 2]
    dec.assert_awaited_once_with(db_session, {1: 2, 2: 1})

    checkout_data, orders_data, passed_products = create.await_args.args[1:]
    assert checkout_data["total_amount"] == Decimal("400.00")       # 100*2 + 200*1
    assert checkout_data["buyer_id"] == 1 and checkout_data["notes"] == "Note"
    assert len(orders_data) == 1                                    # 同一個賣家：不拆單
    order_data, items = orders_data[0]
    assert order_data["seller_id"] == 9 and order_data["total_amount"] == Decimal("400.00")
    assert [(i["product_id"], i["quantity"], i["total_price"]) for i in items] == [
        (1, 2, Decimal("200.00")), (2, 1, Decimal("200.00"))]
    assert passed_products is products
    # 回應中的商品庫存為扣減後的值
    assert (p1.stock_quantity, p2.stock_quantity) == (8, 4)


@pytest.mark.asyncio
async def test_mixed_seller_cart_is_split_into_one_order_per_seller(db_session):
    """3 個賣家的商品 → 一筆 checkout、3 筆訂單；每筆訂單只含自己賣家的商品，金額各自加總。"""
    products = {
        1: _product(1, "A1", 100.0, 10, seller_id=20),
        2: _product(2, "B1", 50.0, 10, seller_id=10),
        3: _product(3, "A2", 30.0, 10, seller_id=20),
        4: _product(4, "C1", 7.0, 10, seller_id=30),
    }
    cart = [(4, 3), (1, 1), (2, 2), (3, 1)]
    t, l, d, c = _patch_create(cart, products)
    with t, l, d as dec, c as create:
        await OrderService.create_order_from_cart(db_session, 1, MockOrderCreate("Addr", "N"), idempotency_key="k")

    dec.assert_awaited_once_with(db_session, {1: 1, 2: 2, 3: 1, 4: 3})   # 庫存仍一次扣完
    checkout_data, orders_data, _ = create.await_args.args[1:]
    by_seller = {o["seller_id"]: (o, items) for o, items in orders_data}
    assert [o["seller_id"] for o, _ in orders_data] == [10, 20, 30]      # 依賣家排序，結果穩定
    assert [i["product_id"] for i in by_seller[20][1]] == [1, 3]
    assert by_seller[10][0]["total_amount"] == Decimal("100.00")
    assert by_seller[20][0]["total_amount"] == Decimal("130.00")
    assert by_seller[30][0]["total_amount"] == Decimal("21.00")
    assert checkout_data["total_amount"] == Decimal("251.00")
    assert checkout_data["idempotency_key"] == "k"
    assert all(o["status"] == OrderStatus.PENDING and o["shipping_address"] == "Addr" and o["buyer_id"] == 1
               for o, _ in orders_data)
    assert all("idempotency_key" not in o for o, _ in orders_data)     # key 只記在 checkout


@pytest.mark.asyncio
async def test_one_sellers_stock_shortage_fails_the_whole_checkout(db_session):
    products = {1: _product(1, "A", 10.0, 10, seller_id=20), 2: _product(2, "B", 10.0, 1, seller_id=30)}
    t, l, d, c = _patch_create([(1, 1), (2, 5)], products)
    with t, l, d as dec, c as create:
        with pytest.raises(HTTPException) as exc:
            await OrderService.create_order_from_cart(db_session, 1, MockOrderCreate("Addr"))
    assert exc.value.status_code == 400
    dec.assert_not_awaited(); create.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_order_from_cart_bulk_decrement_short_is_409(db_session):
    """鎖內檢查通過但 UPDATE 回傳筆數不足（防線）→ 409，不建立訂單。"""
    products = {1: _product(1, "P1", 100.0, 10), 2: _product(2, "P2", 200.0, 5)}
    t, l, d, c = _patch_create([(1, 2), (2, 1)], products, remaining={1: 8})
    with t, l, d, c as create:
        with pytest.raises(HTTPException) as exc:
            await OrderService.create_order_from_cart(db_session, 1, MockOrderCreate("Test Address"))
    assert exc.value.status_code == 409
    create.assert_not_awaited()


def _patch_pay(paid_ids, checkout=None):
    return patch("app.repositories.order.order_repo.pay_checkout", new_callable=AsyncMock, return_value=paid_ids)


@pytest.mark.asyncio
async def test_simulate_payment_pays_the_whole_checkout(db_session):
    mock_order = MockOrder(1, 1, Decimal('100.00'), OrderStatus.PENDING, PaymentStatus.PENDING, checkout_id=7)
    updated_order = MockOrder(1, 1, Decimal('100.00'), OrderStatus.PAID, PaymentStatus.COMPLETED)

    with patch("app.repositories.order.order_repo.get_order_with_items", side_effect=[mock_order, updated_order]), \
         _patch_pay([1, 2]) as pay:
        result = await OrderService.simulate_payment(db_session, 1, 1)

    assert result.status == OrderStatus.PAID
    pay.assert_awaited_once_with(db_session, 7, 1, created_within=timedelta(minutes=30))


@pytest.mark.asyncio
async def test_simulate_payment_other_buyer_gets_404(db_session):
    mock_order = MockOrder(1, 1, Decimal('100.00'), OrderStatus.PENDING, PaymentStatus.PENDING)
    with patch("app.repositories.order.order_repo.get_order_with_items", return_value=mock_order):
        with pytest.raises(HTTPException) as exc:
            await OrderService.simulate_payment(db_session, 1, user_id=2)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_simulate_payment_order_not_pending_is_400_without_paying_siblings(db_session):
    """這筆已取消：不能拿它去付同一筆結帳的其他訂單。"""
    cancelled = MockOrder(1, 1, Decimal('100.00'), OrderStatus.CANCELLED, PaymentStatus.FAILED)
    with patch("app.repositories.order.order_repo.get_order_with_items", return_value=cancelled), \
         _patch_pay([2]) as pay:
        with pytest.raises(HTTPException) as exc:
            await OrderService.simulate_payment(db_session, 1, 1)
    assert exc.value.detail == "Order cannot be paid"
    pay.assert_not_awaited()


@pytest.mark.asyncio
async def test_simulate_payment_concurrently_cancelled(db_session):
    mock_order = MockOrder(1, 1, Decimal('100.00'), OrderStatus.PENDING, PaymentStatus.PENDING)
    checkout = MagicMock(orders=[MockOrder(1, 1, 0, OrderStatus.CANCELLED, PaymentStatus.FAILED)])
    with patch("app.repositories.order.order_repo.get_order_with_items", return_value=mock_order), \
         patch("app.repositories.order.order_repo.get_checkout_with_orders", new_callable=AsyncMock, return_value=checkout), \
         _patch_pay([]):
        with pytest.raises(HTTPException) as exc:
            await OrderService.simulate_payment(db_session, 1, 1)
    assert exc.value.status_code == 400
    assert exc.value.detail == "Order cannot be paid"


@pytest.mark.asyncio
async def test_simulate_payment_after_deadline(db_session):
    """UPDATE 沒有更新任何列但仍有 PENDING → 已超過付款期限（逾時 job 尚未掃到）。"""
    mock_order = MockOrder(1, 1, Decimal('100.00'), OrderStatus.PENDING, PaymentStatus.PENDING)
    checkout = MagicMock(orders=[mock_order])
    with patch("app.repositories.order.order_repo.get_order_with_items", return_value=mock_order), \
         patch("app.repositories.order.order_repo.get_checkout_with_orders", new_callable=AsyncMock, return_value=checkout), \
         _patch_pay([]):
        with pytest.raises(HTTPException) as exc:
            await OrderService.simulate_payment(db_session, 1, 1)
    assert exc.value.status_code == 400
    assert exc.value.detail == "Payment deadline has passed"


@pytest.mark.asyncio
async def test_pay_checkout_requires_owner_and_returns_checkout(db_session):
    mine = MagicMock(buyer_id=1, orders=[])
    with patch("app.repositories.order.order_repo.get_checkout_with_orders", new_callable=AsyncMock,
               return_value=mine), _patch_pay([5, 6]) as pay:
        assert await OrderService.pay_checkout(db_session, 7, 1) is mine
        pay.assert_awaited_once()
        with pytest.raises(HTTPException) as exc:
            await OrderService.pay_checkout(db_session, 7, 2)
    assert exc.value.status_code == 404
