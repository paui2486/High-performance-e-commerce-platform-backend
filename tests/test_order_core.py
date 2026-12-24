"""結帳以 Core 建立 checkout / 訂單 / 明細（一條 CTE），並直接回傳 Checkout schema（報告 §7.32）。"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.responses import JSONResponse
from fastapi.routing import serialize_response
from fastapi.utils import create_model_field

from app.models.order import Checkout as CheckoutModel, Order as OrderModel, OrderItem as OrderItemModel
from app.models.order import OrderStatus, PaymentStatus
from app.models.product import Product
from app.repositories import order as order_module
from app.repositories.order import order_repo
from app.schemas.order import Checkout

T0 = datetime(2026, 12, 22, 1, 2, 3, 456789, tzinfo=timezone.utc)
ADDRESS = '台北市 "信義" 路\n1 號'
NOTES = "備註 \\ tab\t"


def _product(id, seller_id, price, stock, name="p"):
    return Product(id=id, name=name, description="d", price=Decimal(price), stock_quantity=stock,
                   category="c", image_url=None, is_active=True, seller_id=seller_id)


def _orders_data(products, quantities):
    """與 OrderService.create_order_from_cart 相同的形狀：依賣家排序，明細依 product_id 排序。"""
    by_seller = {}
    for pid in sorted(quantities):
        p = products[pid]
        by_seller.setdefault(p.seller_id, []).append({
            "product_id": pid, "quantity": quantities[pid],
            "unit_price": p.price, "total_price": p.price * quantities[pid]})
    orders = []
    for seller_id in sorted(by_seller):
        items = by_seller[seller_id]
        orders.append(({
            "buyer_id": 1, "seller_id": seller_id,
            "total_amount": sum((i["total_price"] for i in items), Decimal("0.00")),
            "status": OrderStatus.PENDING, "payment_status": PaymentStatus.PENDING,
            "shipping_address": ADDRESS, "notes": NOTES,
        }, items))
    checkout = {"buyer_id": 1, "total_amount": sum((o["total_amount"] for o, _ in orders), Decimal("0.00")),
                "shipping_address": ADDRESS, "notes": NOTES, "idempotency_key": "k-1"}
    return checkout, orders


def _fake_db(rows):
    conn = MagicMock()
    conn.execute = AsyncMock(return_value=MagicMock(all=lambda: rows))
    db = AsyncMock()
    db.connection = AsyncMock(return_value=conn)
    return db, conn


def _returned_rows(orders_data):
    """模擬 _CREATE_CHECKOUT_SQL 的輸出：id 依給定順序配發，依 (order id, item id) 排序。"""
    rows, item_id = [], 500
    for n, (od, items) in enumerate(orders_data):
        for it in items:
            item_id += 1
            rows.append(SimpleNamespace(
                checkout_id=42, checkout_created_at=T0, order_id=100 + n, order_number=f"ORD-{n}",
                seller_id=od["seller_id"], created_at=T0, updated_at=T0, item_id=item_id,
                product_id=it["product_id"], quantity=it["quantity"],
                unit_price=it["unit_price"], total_price=it["total_price"]))
    return rows


PRODUCTS = {
    1: _product(1, 20, "100.00", 8, name='商品 "甲"\n第一'),
    2: _product(2, 10, "0.10", 3),
    3: _product(3, 20, "30.00", 0),
}
QUANTITIES = {1: 2, 2: 3, 3: 1}


@pytest.mark.asyncio
async def test_single_statement_with_array_params():
    checkout_data, orders_data = _orders_data(PRODUCTS, QUANTITIES)
    db, conn = _fake_db(_returned_rows(orders_data))
    await order_repo.create_checkout_with_orders(db, checkout_data, orders_data, PRODUCTS)

    assert conn.execute.await_count == 1              # 原本 3 條 INSERT
    stmt, params = conn.execute.await_args.args
    assert stmt is order_module._CREATE_CHECKOUT_SQL  # 模組層級 text()：每次都是同一條已快取的 SQL
    assert params["o_sellers"] == [10, 20]
    assert params["o_totals"] == [Decimal("0.30"), Decimal("230.00")]
    assert params["o_statuses"] == ["PENDING", "PENDING"]   # PostgreSQL enum label 是成員名稱
    assert params["o_payments"] == ["PENDING", "PENDING"]
    assert params["i_sellers"] == [10, 20, 20]
    assert params["i_products"] == [2, 1, 3]
    assert params["i_qtys"] == [3, 2, 1]
    assert params["checkout_total"] == Decimal("230.30")
    assert params["idempotency_key"] == "k-1"
    assert params["checkout_number"].startswith("CHK-") and all(n.startswith("ORD-") for n in params["o_numbers"])


def test_sql_inserts_all_three_tables_and_links_items_by_seller():
    sql = order_module._CREATE_CHECKOUT_SQL.text
    for table in ("checkouts", "orders", "order_items"):
        assert f"INSERT INTO {table}" in sql
    assert "JOIN o USING (seller_id)" in sql
    assert sql.count("WITH ORDINALITY") == 2 and sql.count("ORDER BY v.ord") == 2
    assert "CAST(:o_statuses AS orderstatus[])" in sql


@pytest.mark.asyncio
async def test_builds_checkout_schema_grouped_by_order():
    checkout_data, orders_data = _orders_data(PRODUCTS, QUANTITIES)
    db, _ = _fake_db(_returned_rows(orders_data))
    co = await order_repo.create_checkout_with_orders(db, checkout_data, orders_data, PRODUCTS)

    assert isinstance(co, Checkout)
    assert (co.id, co.total_amount, co.created_at) == (42, Decimal("230.30"), T0)
    assert co.payment_deadline == T0 + timedelta(minutes=30)
    assert [(o.id, o.seller_id, [i.product_id for i in o.order_items]) for o in co.orders] == [
        (100, 10, [2]), (101, 20, [1, 3])]
    o = co.orders[1]
    assert (o.status, o.payment_status, o.checkout_id, o.flash_sale_id) == (
        OrderStatus.PENDING, PaymentStatus.PENDING, 42, None)
    assert o.payment_deadline == T0 + timedelta(minutes=30)
    assert [i.product.stock_quantity for i in o.order_items] == [8, 0]


@pytest.mark.asyncio
async def test_row_count_mismatch_raises():
    checkout_data, orders_data = _orders_data(PRODUCTS, QUANTITIES)
    db, _ = _fake_db(_returned_rows(orders_data)[:2])
    with pytest.raises(RuntimeError):
        await order_repo.create_checkout_with_orders(db, checkout_data, orders_data, PRODUCTS)


def _orm_checkout(checkout_data, orders_data):
    """同一筆結帳以 ORM 物件表示（GET /orders/checkouts/{id} 與舊版下單回應的來源）。"""
    rows = _returned_rows(orders_data)
    orders = {}
    for r in rows:
        od = next(o for o, _ in orders_data if o["seller_id"] == r.seller_id)
        order = orders.get(r.order_id)
        if order is None:
            order = OrderModel(id=r.order_id, order_number=r.order_number, checkout_id=42, flash_sale_id=None,
                               created_at=T0, updated_at=T0, **od)
            order.order_items = []
            orders[r.order_id] = order
        item = OrderItemModel(id=r.item_id, order_id=r.order_id, product_id=r.product_id, quantity=r.quantity,
                              unit_price=r.unit_price, total_price=r.total_price)
        item.product = PRODUCTS[r.product_id]
        order.order_items.append(item)
    co = CheckoutModel(id=42, checkout_number="CHK-1", created_at=T0, **checkout_data)
    co.orders = list(orders.values())
    return co


@pytest.mark.asyncio
async def test_response_bytes_identical_to_response_model_path():
    """新路由（schema.model_dump_json）與舊路由（response_model + JSONResponse）輸出逐位元組相同。"""
    checkout_data, orders_data = _orders_data(PRODUCTS, QUANTITIES)
    db, conn = _fake_db(_returned_rows(orders_data))
    co = await order_repo.create_checkout_with_orders(db, checkout_data, orders_data, PRODUCTS)
    co = co.model_copy(update={"checkout_number": "CHK-1"})   # 編號是隨機產生的

    orm = _orm_checkout(checkout_data, orders_data)
    field = create_model_field(name="resp", mode="serialization", type_=Checkout)
    old_body = JSONResponse(await serialize_response(field=field, response_content=orm, is_coroutine=True)).body
    new_body = Checkout.model_validate(co).model_dump_json().encode()
    assert new_body == old_body
    assert Checkout.model_validate(orm).model_dump_json() == co.model_dump_json()


@pytest.mark.asyncio
async def test_lock_for_order_returns_transient_products_usable_by_purchasability():
    from app.repositories.product import product_repo, _LOCK_FOR_ORDER_STMT
    row = SimpleNamespace(id=7, _mapping=dict(
        name="n", description=None, price=Decimal("1.00"), stock_quantity=2, category=None,
        image_url=None, id=7, seller_id=3, is_active=True))
    db, conn = _fake_db([])
    conn.execute = AsyncMock(return_value=[row])
    products = await product_repo.lock_for_order(db, [7])
    p = products[7]
    assert isinstance(p, Product) and p.seller_id == 3
    assert p.unavailable_reason(2) is None and p.unavailable_reason(3) == "insufficient_stock"
    assert conn.execute.await_args.args[0] is _LOCK_FOR_ORDER_STMT
    assert _LOCK_FOR_ORDER_STMT._generate_cache_key() is not None


def test_take_cart_items_statement_is_cacheable():
    from app.repositories.cart import _TAKE_CART_ITEMS_STMT
    assert _TAKE_CART_ITEMS_STMT._generate_cache_key() is not None
