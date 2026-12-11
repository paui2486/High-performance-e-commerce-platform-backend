import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from datetime import timedelta
from decimal import Decimal
from fastapi import HTTPException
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
    def __init__(self, id, buyer_id, total_amount, status, payment_status):
        self.id = id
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

@pytest.mark.asyncio
async def test_create_order_from_cart_empty(db_session):
    with patch("app.repositories.cart.cart_repo.get_user_cart_items", return_value=[]):
        order_in = MockOrderCreate("Test Address")
        with pytest.raises(HTTPException) as exc:
            await OrderService.create_order_from_cart(db_session, 1, order_in)
        assert exc.value.status_code == 400
        assert exc.value.detail == "Cart is empty"

@pytest.mark.asyncio
async def test_create_order_from_cart_inactive_product(db_session):
    product = MockProduct(1, "Test Product", 10.0, 10, is_active=False)
    cart_items = [MockCartItem(product, 1)]

    with patch("app.repositories.cart.cart_repo.get_user_cart_items", return_value=cart_items):
        order_in = MockOrderCreate("Test Address")
        with pytest.raises(HTTPException) as exc:
            await OrderService.create_order_from_cart(db_session, 1, order_in)
        assert exc.value.status_code == 400
        assert "no longer available" in exc.value.detail

@pytest.mark.asyncio
async def test_create_order_from_cart_insufficient_stock(db_session):
    product = MockProduct(1, "Test Product", 10.0, 5, is_active=True)
    cart_items = [MockCartItem(product, 10)]

    with patch("app.repositories.cart.cart_repo.get_user_cart_items", return_value=cart_items):
        order_in = MockOrderCreate("Test Address")
        with pytest.raises(HTTPException) as exc:
            await OrderService.create_order_from_cart(db_session, 1, order_in)
        assert exc.value.status_code == 400
        assert "Insufficient stock" in exc.value.detail

@pytest.mark.asyncio
async def test_create_order_from_cart_success(db_session):
    product1 = MockProduct(1, "P1", 100.0, 10)
    product2 = MockProduct(2, "P2", 200.0, 5)
    cart_items = [MockCartItem(product1, 2), MockCartItem(product2, 1)]
    # Total: 100*2 + 200*1 = 400

    mock_order = MockOrder(1, 1, Decimal('400.00'), OrderStatus.PENDING, PaymentStatus.PENDING)

    with patch("app.repositories.cart.cart_repo.get_user_cart_items", return_value=cart_items), \
         patch("app.repositories.order.order_repo.create_order_with_items", return_value=mock_order) as mock_create_order, \
         patch("app.repositories.product.product_repo.decrease_stock", new_callable=AsyncMock, return_value=True) as mock_decrease_stock, \
         patch("app.repositories.cart.cart_repo.clear_cart", new_callable=AsyncMock) as mock_clear_cart, \
         patch("app.repositories.order.order_repo.get_order_with_items", return_value=mock_order):

        order_in = MockOrderCreate("Test Address", "Note")
        result = await OrderService.create_order_from_cart(db_session, 1, order_in)

        assert result == mock_order

        # Verify order creation arguments
        args = mock_create_order.call_args
        assert args is not None
        # args[0][1] is order_data
        order_data = args[0][1]
        assert order_data["total_amount"] == Decimal('400.00')
        assert order_data["buyer_id"] == 1

        # Verify stock decrements (sorted by product_id to avoid deadlocks)
        assert mock_decrease_stock.call_count == 2
        assert [c.args for c in mock_decrease_stock.call_args_list] == [
            (db_session, 1, 2),
            (db_session, 2, 1),
        ]

        # Verify cart cleared
        mock_clear_cart.assert_called_once_with(db_session, 1, item_ids=[c.id for c in cart_items])

@pytest.mark.asyncio
async def test_create_order_from_cart_stock_taken_concurrently(db_session):
    """Pre-check passes on a stale value, but the atomic decrement fails -> 409, no order created."""
    product1 = MockProduct(1, "P1", 100.0, 10)
    product2 = MockProduct(2, "P2", 200.0, 5)
    # cart order intentionally unsorted
    cart_items = [MockCartItem(product2, 1), MockCartItem(product1, 2)]

    with patch("app.repositories.cart.cart_repo.get_user_cart_items", return_value=cart_items), \
         patch("app.repositories.product.product_repo.decrease_stock", new_callable=AsyncMock, side_effect=[True, False]) as mock_decrease_stock, \
         patch("app.repositories.order.order_repo.create_order_with_items", new_callable=AsyncMock) as mock_create_order, \
         patch("app.repositories.cart.cart_repo.clear_cart", new_callable=AsyncMock) as mock_clear_cart:

        with pytest.raises(HTTPException) as exc:
            await OrderService.create_order_from_cart(db_session, 1, MockOrderCreate("Test Address"))

        assert exc.value.status_code == 409
        assert "P2" in exc.value.detail
        # locks taken in product_id order
        assert [c.args[1] for c in mock_decrease_stock.call_args_list] == [1, 2]
        mock_create_order.assert_not_called()
        mock_clear_cart.assert_not_called()


@pytest.mark.asyncio
async def test_simulate_payment_success(db_session):
    mock_order = MockOrder(1, 1, Decimal('100.00'), OrderStatus.PENDING, PaymentStatus.PENDING)
    updated_order = MockOrder(1, 1, Decimal('100.00'), OrderStatus.PAID, PaymentStatus.COMPLETED)

    with patch("app.repositories.order.order_repo.get_order_with_items", side_effect=[mock_order, updated_order]), \
         patch("app.repositories.order.order_repo.compare_and_set_status", new_callable=AsyncMock, return_value=True) as mock_cas:

        result = await OrderService.simulate_payment(db_session, 1, 1)

        assert result.status == OrderStatus.PAID
        mock_cas.assert_awaited_once_with(
            db_session, 1,
            expected_status=OrderStatus.PENDING,
            new_status=OrderStatus.PAID,
            new_payment_status=PaymentStatus.COMPLETED,
            created_within=timedelta(minutes=30),
        )


@pytest.mark.asyncio
async def test_simulate_payment_other_buyer_gets_404(db_session):
    mock_order = MockOrder(1, 1, Decimal('100.00'), OrderStatus.PENDING, PaymentStatus.PENDING)
    with patch("app.repositories.order.order_repo.get_order_with_items", return_value=mock_order):
        with pytest.raises(HTTPException) as exc:
            await OrderService.simulate_payment(db_session, 1, user_id=2)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_simulate_payment_not_pending_or_concurrently_cancelled(db_session):
    mock_order = MockOrder(1, 1, Decimal('100.00'), OrderStatus.PENDING, PaymentStatus.PENDING)
    cancelled = MockOrder(1, 1, Decimal('100.00'), OrderStatus.CANCELLED, PaymentStatus.FAILED)
    with patch("app.repositories.order.order_repo.get_order_with_items", side_effect=[mock_order, cancelled]), \
         patch("app.repositories.order.order_repo.compare_and_set_status", new_callable=AsyncMock, return_value=False):
        with pytest.raises(HTTPException) as exc:
            await OrderService.simulate_payment(db_session, 1, 1)
    assert exc.value.status_code == 400
    assert exc.value.detail == "Order cannot be paid"


@pytest.mark.asyncio
async def test_simulate_payment_after_deadline(db_session):
    """CAS 失敗但訂單仍是 PENDING → 已超過付款期限（逾時 job 尚未掃到）。"""
    mock_order = MockOrder(1, 1, Decimal('100.00'), OrderStatus.PENDING, PaymentStatus.PENDING)
    with patch("app.repositories.order.order_repo.get_order_with_items", return_value=mock_order), \
         patch("app.repositories.order.order_repo.compare_and_set_status", new_callable=AsyncMock, return_value=False):
        with pytest.raises(HTTPException) as exc:
            await OrderService.simulate_payment(db_session, 1, 1)
    assert exc.value.status_code == 400
    assert exc.value.detail == "Payment deadline has passed"
