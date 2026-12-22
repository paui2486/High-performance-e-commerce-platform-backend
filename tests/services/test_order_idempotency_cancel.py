"""下單 Idempotency-Key 與買家取消訂單。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from app.models.order import Checkout as CheckoutModel, OrderStatus, PaymentStatus
from app.repositories.product import product_repo
from app.services.order import OrderService

ORDER_IN = SimpleNamespace(shipping_address="Taipei", notes=None)


def _order(id=1, buyer_id=1, status=OrderStatus.PENDING, payment=PaymentStatus.PENDING,
           address="Taipei", notes=None, items=()):
    return SimpleNamespace(
        id=id, buyer_id=buyer_id, status=status, payment_status=payment,
        shipping_address=address, notes=notes,
        order_items=[SimpleNamespace(product_id=p, quantity=q) for p, q in items],
    )


def _lookup(*results):
    return patch("app.repositories.order.order_repo.get_checkout_by_idempotency_key",
                 new_callable=AsyncMock, side_effect=list(results))


def _create(**kw):
    return patch("app.services.order.OrderService.create_order_from_cart", new_callable=AsyncMock, **kw)


@pytest.fixture
def db():
    return AsyncMock()


# ---- Idempotency-Key ---------------------------------------------------------

@pytest.mark.asyncio
async def test_no_key_creates_order_without_lookup(db):
    created = _order()
    with _lookup() as lookup, _create(return_value=created) as create:
        order, replayed = await OrderService.place_order(db, 1, ORDER_IN, None)
    assert (order, replayed) == (created, False)
    lookup.assert_not_awaited()
    create.assert_awaited_once_with(db, 1, ORDER_IN)


@pytest.mark.asyncio
async def test_new_key_creates_order_and_stores_key(db):
    created = _order()
    with _lookup(None) as lookup, _create(return_value=created) as create:
        order, replayed = await OrderService.place_order(db, 1, ORDER_IN, "k-1")
    assert (order, replayed) == (created, False)
    lookup.assert_awaited_once_with(db, 1, "k-1")
    create.assert_awaited_once_with(db, 1, ORDER_IN, idempotency_key="k-1")
    db.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_sequential_retry_returns_existing_order_without_creating(db):
    existing = _order(id=42)
    with _lookup(existing), _create() as create:
        order, replayed = await OrderService.place_order(db, 1, ORDER_IN, "k-1")
    assert (order, replayed) == (existing, True)
    create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("address,notes", [("Kaohsiung", None), ("Taipei", "leave at door")])
async def test_key_reused_with_different_body_is_422(db, address, notes):
    with _lookup(_order(address=address, notes=notes)), _create() as create:
        with pytest.raises(HTTPException) as exc:
            await OrderService.place_order(db, 1, ORDER_IN, "k-1")
    assert exc.value.status_code == 422
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_retry_empty_cart_rolls_back_and_returns_winner(db):
    """後到的請求在購物車鎖上等到先到者 commit，取不到項目（400）→ rollback 後找到先到者的訂單。"""
    winner = _order(id=7)
    empty = HTTPException(status_code=400, detail="Cart is empty")
    with _lookup(None, winner), _create(side_effect=empty):
        order, replayed = await OrderService.place_order(db, 1, ORDER_IN, "k-1")
    assert (order, replayed) == (winner, True)
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_concurrent_retry_unique_violation_returns_winner(db):
    """後到者購物車有其他商品，寫入訂單時撞到唯一索引 → rollback（庫存、購物車恢復）後回傳先到者的訂單。"""
    winner = _order(id=7)
    dup = IntegrityError("INSERT", {}, Exception("uq_orders_buyer_idempotency_key"))
    with _lookup(None, winner), _create(side_effect=dup):
        order, replayed = await OrderService.place_order(db, 1, ORDER_IN, "k-1")
    assert (order, replayed) == (winner, True)
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    HTTPException(status_code=400, detail="Insufficient stock for product 'A'"),
    IntegrityError("INSERT", {}, Exception("other constraint")),
])
async def test_real_failure_with_key_is_raised_unchanged(db, error):
    with _lookup(None, None), _create(side_effect=error):
        with pytest.raises(type(error)) as exc:
            await OrderService.place_order(db, 1, ORDER_IN, "k-1")
    assert exc.value is error
    db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_order_from_cart_writes_key_into_checkout_row(db):
    from tests.services.test_order import _patch_create, _product
    products = {10: _product(10, "A", 100, 5)}
    t, l, d, c = _patch_create([(10, 1)], products)
    with t, l, d, c as create:
        await OrderService.create_order_from_cart(db, 1, ORDER_IN, idempotency_key="k-1")
    assert create.await_args.args[1]["idempotency_key"] == "k-1"


def test_unique_partial_index_declared():
    idx = {i.name: i for i in CheckoutModel.__table__.indexes}["uq_checkouts_buyer_idempotency_key"]
    assert idx.unique
    assert [c.name for c in idx.columns] == ["buyer_id", "idempotency_key"]
    assert str(idx.dialect_options["postgresql"]["where"]) == "idempotency_key IS NOT NULL"


def _order_payload():
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    order = {"id": 43, "order_number": "ORD-X", "total_amount": "10.00", "status": "pending",
             "payment_status": "pending", "buyer_id": 1, "checkout_id": 42, "seller_id": 9,
             "shipping_address": "Taipei", "created_at": now, "updated_at": now, "order_items": []}
    return {"id": 42, "checkout_number": "CHK-X", "buyer_id": 1, "total_amount": "10.00",
            "shipping_address": "Taipei", "created_at": now, "orders": [order]}


def test_router_header_validation():
    from fastapi.testclient import TestClient
    from app.main import app
    from app.dependencies.auth import get_current_user
    from app.database import get_write_db

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    app.dependency_overrides[get_write_db] = lambda: AsyncMock()
    try:
        client = TestClient(app)
        for bad in ["x" * 65, "has space", "中文"]:
            r = client.post("/api/v1/orders/", json={"shipping_address": "Taipei"},
                            headers={"Idempotency-Key": bad.encode("utf-8")})
            assert r.status_code == 422, (bad, r.status_code)
        with patch("app.services.order.OrderService.place_order", new_callable=AsyncMock,
                   return_value=(_order_payload(), True)) as place, \
             patch("app.ratelimit.get_settings") as s:
            s.return_value.RATE_LIMIT_ENABLED = False
            r = client.post("/api/v1/orders/", json={"shipping_address": "Taipei"},
                            headers={"Idempotency-Key": "550e8400-e29b-41d4-a716-446655440000"})
        assert place.await_args.args[3] == "550e8400-e29b-41d4-a716-446655440000"
        assert r.status_code == 200 and r.json()["id"] == 42
        assert r.json()["orders"][0]["seller_id"] == 9
        assert r.headers.get("Idempotent-Replayed") == "true"
    finally:
        app.dependency_overrides.clear()


# ---- 買家取消 ----------------------------------------------------------------

def _patch_cancel(order, cas=True, reloaded=None):
    return (
        patch("app.repositories.order.order_repo.get_order_with_items", new_callable=AsyncMock,
              side_effect=[order, reloaded or order]),
        patch("app.repositories.order.order_repo.compare_and_set_status", new_callable=AsyncMock,
              return_value=cas),
        patch("app.repositories.product.product_repo.increase_stock_bulk", new_callable=AsyncMock),
    )


@pytest.mark.asyncio
async def test_buyer_cancels_unpaid_order_and_stock_is_restored(db):
    order = _order(items=[(10, 2), (11, 1)])
    g, c, r = _patch_cancel(order)
    with g, c as cas, r as restock:
        await OrderService.cancel_by_buyer(db, 1, user_id=1)
    cas.assert_awaited_once_with(db, 1, expected_status=OrderStatus.PENDING,
                                 new_status=OrderStatus.CANCELLED, new_payment_status=None)
    restock.assert_awaited_once_with(db, {10: 2, 11: 1})


@pytest.mark.asyncio
async def test_buyer_cancels_paid_order_marks_refunded(db):
    order = _order(status=OrderStatus.PAID, payment=PaymentStatus.COMPLETED, items=[(10, 3)])
    g, c, r = _patch_cancel(order)
    with g, c as cas, r as restock:
        await OrderService.cancel_by_buyer(db, 1, user_id=1)
    assert cas.await_args.kwargs["expected_status"] == OrderStatus.PAID
    assert cas.await_args.kwargs["new_payment_status"] == PaymentStatus.REFUNDED
    restock.assert_awaited_once_with(db, {10: 3})


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [None, _order(buyer_id=2)])
async def test_cancel_missing_or_others_order_is_404(db, order):
    g, c, r = _patch_cancel(order)
    with g, c as cas, r as restock:
        with pytest.raises(HTTPException) as exc:
            await OrderService.cancel_by_buyer(db, 1, user_id=1)
    assert exc.value.status_code == 404
    cas.assert_not_awaited(); restock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("st,detail", [
    (OrderStatus.CANCELLED, "Order is already cancelled"),
    (OrderStatus.PROCESSING, "Order cannot be cancelled in status 'processing'; please contact the seller"),
    (OrderStatus.SHIPPED, "Order cannot be cancelled in status 'shipped'; please contact the seller"),
    (OrderStatus.DELIVERED, "Order cannot be cancelled in status 'delivered'; please contact the seller"),
])
async def test_cancel_not_allowed_states_are_409(db, st, detail):
    g, c, r = _patch_cancel(_order(status=st))
    with g, c as cas, r as restock:
        with pytest.raises(HTTPException) as exc:
            await OrderService.cancel_by_buyer(db, 1, user_id=1)
    assert (exc.value.status_code, exc.value.detail) == (409, detail)
    cas.assert_not_awaited(); restock.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_lost_race_is_409_and_does_not_restock(db):
    """同時被付款 / 逾時取消 / 賣家改狀態：CAS 失敗，不歸還庫存（避免歸還兩次）。"""
    g, c, r = _patch_cancel(_order(items=[(10, 1)]), cas=False)
    with g, c, r as restock:
        with pytest.raises(HTTPException) as exc:
            await OrderService.cancel_by_buyer(db, 1, user_id=1)
    assert exc.value.status_code == 409
    restock.assert_not_awaited()


@pytest.mark.asyncio
async def test_increase_stock_bulk_locks_in_id_order_then_single_update():
    db = AsyncMock()
    db.info = {}  # AsyncSession.info：記錄待失效的商品快取
    db.connection = AsyncMock(return_value=db)  # Core 敘述在 session 的連線上執行：同一個 mock 記錄
    await product_repo.increase_stock_bulk(db, {12: 1, 10: 2})
    lock_sql, update_sql = [
        str(c.args[0].compile(dialect=postgresql.dialect())) for c in db.execute.await_args_list]
    assert "FOR UPDATE" in lock_sql and "ORDER BY products.id" in lock_sql
    assert update_sql.startswith("UPDATE products SET stock_quantity=(products.stock_quantity + v.qty)")
    assert "FROM unnest(" in update_sql
    assert db.execute.await_args_list[1].args[1] == {"ids": [10, 12], "qtys": [2, 1]}


@pytest.mark.asyncio
async def test_increase_stock_bulk_empty_is_noop():
    db = AsyncMock()
    db.info = {}  # AsyncSession.info：記錄待失效的商品快取
    await product_repo.increase_stock_bulk(db, {})
    db.execute.assert_not_awaited()
