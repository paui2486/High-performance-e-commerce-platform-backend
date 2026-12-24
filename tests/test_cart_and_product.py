from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.models.product import Product as ProductModel
from app.repositories.cart import cart_repo
from app.schemas.product import Product, ProductCreate, ProductUpdate
from app.services.cart import cart_service


def product(**kw):
    data = dict(id=5, name="p", description=None, price=Decimal("10.00"), stock_quantity=10,
                category=None, image_url=None, is_active=True, seller_id=1)
    data.update(kw)
    # 真正的 ORM 物件（transient）：service 透過 Product 上的可購買判斷（hybrid）檢查
    return ProductModel(**data)


# ---- 購物車：原子 upsert ----------------------------------------------------

def compiled(stmt):
    return str(stmt.compile(dialect=postgresql.dialect()))


def _conn_db(first):
    """Core 敘述在 session 的連線上執行：db.connection() 回傳的連線記錄呼叫。"""
    conn = MagicMock()
    conn.execute = AsyncMock(return_value=MagicMock(first=lambda: first))
    db = AsyncMock()
    db.connection = AsyncMock(return_value=conn)
    return db, conn


@pytest.mark.asyncio
async def test_add_quantity_is_single_atomic_upsert():
    from app.repositories import cart as cart_module
    db, conn = _conn_db("row")
    assert await cart_repo.add_quantity(db, 1, 5, 2, 100) == "row"
    assert conn.execute.await_count == 1
    stmt, params = conn.execute.call_args.args
    assert stmt is cart_module._ADD_QUANTITY_SQL           # 預先建立、可快取的語句
    assert params == {"user_id": 1, "product_id": 5, "quantity": 2, "max_items": 100}
    sql = " ".join(cart_module._ADD_QUANTITY_SQL.text.split())
    assert "INSERT INTO cart_items (user_id, product_id, quantity) SELECT :user_id, :product_id, :quantity" in sql
    assert "ON CONFLICT (user_id, product_id) DO UPDATE SET quantity = cart_items.quantity + excluded.quantity" in sql
    # 品項上限在同一條 SQL：品項數 < 上限，或這個商品已在購物車中
    assert "WHERE (SELECT count(*) FROM cart_items WHERE user_id = :user_id) < :max_items" in sql
    assert "OR EXISTS (SELECT 1 FROM cart_items WHERE user_id = :user_id AND product_id = :product_id)" in sql
    assert "RETURNING id, user_id, product_id, quantity" in sql


def test_cart_write_statements_are_cacheable():
    """SQLAlchemy 無法快取 insert().on_conflict_do_update()（每次重新編譯）；text() 可以。"""
    from app.repositories import cart as cart_module
    from app.repositories import product as product_module
    for stmt in (cart_module._ADD_QUANTITY_SQL, cart_module._SET_QUANTITY_STMT, product_module._BY_ID_STMT):
        assert stmt._generate_cache_key() is not None


@pytest.mark.asyncio
async def test_add_quantity_returns_none_when_limit_blocks_insert():
    db, _ = _conn_db(None)
    assert await cart_repo.add_quantity(db, 1, 5, 2, 100) is None


@pytest.mark.asyncio
async def test_get_snapshot_returns_transient_product_or_none():
    from app.repositories.product import product_repo, _BY_ID_STMT
    row = SimpleNamespace(_mapping=dict(name="n", description=None, price=Decimal("1.00"), stock_quantity=0,
                                        category=None, image_url=None, id=5, seller_id=1, is_active=False))
    db, conn = _conn_db(row)
    p = await product_repo.get_snapshot(db, 5)
    assert isinstance(p, ProductModel) and p.id == 5
    assert not p.is_purchasable                    # 下架商品也取得到：由 service 以共用判斷決定 404
    stmt, params = conn.execute.call_args.args
    assert stmt is _BY_ID_STMT and params == {"product_id": 5}
    assert "is_active" not in compiled(stmt).split("WHERE")[1]
    db, _ = _conn_db(None)
    assert await product_repo.get_snapshot(db, 5) is None


@pytest.mark.asyncio
async def test_clear_cart_is_single_delete():
    db = AsyncMock()
    db.info = {}  # AsyncSession.info：記錄待失效的商品快取
    await cart_repo.clear_cart(db, 7)
    assert db.execute.await_count == 1
    assert compiled(db.execute.call_args.args[0]).startswith("DELETE FROM cart_items WHERE cart_items.user_id")


@pytest.mark.asyncio
async def test_take_cart_items_is_single_delete_returning():
    db = AsyncMock()
    db.info = {}  # AsyncSession.info：記錄待失效的商品快取
    db.execute.return_value = [(3, 2), (5, 1)]
    db.connection = AsyncMock(return_value=db)  # Core 敘述在 session 的連線上執行：同一個 mock 記錄
    assert await cart_repo.take_cart_items(db, 7) == [(3, 2), (5, 1)]
    assert db.execute.await_count == 1
    sql = compiled(db.execute.call_args.args[0])
    assert sql.startswith("DELETE FROM cart_items USING products WHERE cart_items.user_id")
    # 只取出上架中的商品，下架商品留在購物車
    assert "products.id = cart_items.product_id AND products.is_active = true" in sql
    assert sql.endswith("RETURNING cart_items.product_id, cart_items.quantity")


def _cart_row(id, product_id, quantity, **product_kw):
    return SimpleNamespace(id=id, user_id=1, product_id=product_id, quantity=quantity,
                           product=product(id=product_id, **product_kw))


@pytest.mark.asyncio
async def test_cart_lists_unavailable_items_and_totals_only_available():
    """下架 / 庫存不足的商品不再被隱藏，而是標示出來；total_amount 只計可結帳的項目。"""
    rows = [
        _cart_row(1, 10, 2, price=Decimal("100.00"), stock_quantity=5),
        _cart_row(2, 11, 1, price=Decimal("50.00"), is_active=False),
        _cart_row(3, 12, 4, price=Decimal("10.00"), stock_quantity=3),
    ]
    with patch("app.services.cart.cart_repo.get_user_cart_items", AsyncMock(return_value=rows)):
        cart = await cart_service.get_user_cart(AsyncMock(), 1)
    got = [(i.product_id, i.available, i.unavailable_reason, i.subtotal) for i in cart.items]
    assert got == [
        (10, True, None, Decimal("200.00")),
        (11, False, "inactive", Decimal("50.00")),
        (12, False, "insufficient_stock", Decimal("40.00")),
    ]
    assert cart.total_amount == Decimal("200.00")


@pytest.mark.asyncio
async def test_lock_for_order_locks_in_id_order():
    from app.repositories.product import product_repo
    db = AsyncMock()
    db.info = {}  # AsyncSession.info：記錄待失效的商品快取
    db.execute.return_value = []
    db.connection = AsyncMock(return_value=db)  # Core 敘述在 session 的連線上執行：同一個 mock 記錄
    await product_repo.lock_for_order(db, [9, 3])
    stmt, params = db.execute.call_args.args
    assert compiled(stmt).endswith("ORDER BY products.id FOR UPDATE")
    assert params == {"ids": [9, 3]}
    assert stmt._generate_cache_key() is not None


@pytest.mark.asyncio
async def test_decrease_stock_bulk_is_single_guarded_update():
    from app.repositories.product import product_repo
    db = AsyncMock()
    db.info = {}  # AsyncSession.info：記錄待失效的商品快取
    db.execute.return_value = MagicMock(all=lambda: [(3, 8), (9, 0)])
    db.connection = AsyncMock(return_value=db)  # Core 敘述在 session 的連線上執行：同一個 mock 記錄
    assert await product_repo.decrease_stock_bulk(db, {9: 1, 3: 2}) == {3: 8, 9: 0}
    assert db.execute.await_count == 1
    stmt, params = db.execute.call_args.args
    sql = compiled(stmt)
    # unnest 陣列參數：不論品項數都是同一條可快取的敘述（VALUES(...).data() 沒有 cache key）
    assert "FROM unnest(" in sql and "AS v(id, qty)" in sql
    assert stmt._generate_cache_key() is not None
    assert params == {"ids": [3, 9], "qtys": [2, 1]}
    # 以 Product.can_fulfill(v.qty) 為條件：可購買（上架）且庫存足夠
    assert "products.is_active = true AND products.stock_quantity >= v.qty" in sql
    assert "stock_quantity=(products.stock_quantity - v.qty)" in sql
    assert "RETURNING products.id, products.stock_quantity" in sql


@pytest.mark.asyncio
async def test_stock_bulk_statements_are_cacheable_and_shared():
    from app.repositories import product as product_module
    for stmt in (product_module._DECREASE_STOCK_STMT, product_module._INCREASE_STOCK_STMT):
        assert stmt._generate_cache_key() is not None


@pytest.mark.asyncio
async def test_add_to_cart_uses_loaded_product_without_extra_queries():
    item = SimpleNamespace(id=1, user_id=1, product_id=5, quantity=3)
    with patch("app.services.cart.product_repo.get_snapshot", AsyncMock(return_value=product())), \
         patch("app.services.cart.cart_repo.add_quantity", AsyncMock(return_value=item)) as add:
        result = await cart_service.add_to_cart(AsyncMock(), 1, 5, 2)
    add.assert_awaited_once()
    assert add.await_args.args[-1] == 100           # CART_MAX_ITEMS 預設值傳給 upsert
    assert result.quantity == 3 and result.subtotal == Decimal("30.00")


@pytest.mark.asyncio
async def test_add_to_cart_rejects_when_cart_total_exceeds_stock():
    """分多次加入，累計超過庫存也要擋（原本只檢查單次加入的數量）。"""
    item = SimpleNamespace(id=1, user_id=1, product_id=5, quantity=11)
    with patch("app.services.cart.product_repo.get_snapshot", AsyncMock(return_value=product(stock_quantity=10))), \
         patch("app.services.cart.cart_repo.add_quantity", AsyncMock(return_value=item)):
        with pytest.raises(HTTPException) as exc:
            await cart_service.add_to_cart(AsyncMock(), 1, 5, 2)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_add_to_cart_inactive_product_404():
    with patch("app.services.cart.product_repo.get_snapshot", AsyncMock(return_value=product(is_active=False))):
        with pytest.raises(HTTPException) as exc:
            await cart_service.add_to_cart(AsyncMock(), 1, 5, 1)
    assert exc.value.status_code == 404


# ---- 商品價格驗證 -----------------------------------------------------------

@pytest.mark.parametrize("price", ["0", "-1", "-0.01"])
def test_create_rejects_non_positive_price(price):
    with pytest.raises(ValidationError):
        ProductCreate(name="p", price=Decimal(price))


@pytest.mark.parametrize("field,value", [("price", Decimal("0")), ("price", Decimal("-5")), ("stock_quantity", -1)])
def test_update_rejects_invalid_values(field, value):
    with pytest.raises(ValidationError):
        ProductUpdate(**{field: value})


def test_update_allows_partial_without_price():
    assert ProductUpdate(name="x").price is None


def test_response_schema_does_not_fail_on_legacy_bad_data():
    """DB 中的舊資料不合規時，讀取不能 500。"""
    p = Product.model_validate(product(price=Decimal("0.00")))
    assert p.price == Decimal("0.00")


def test_model_has_price_check_constraint():
    names = {c.name for c in ProductModel.__table__.constraints}
    assert "ck_products_price_positive" in names


# ---- PUT /cart/items/{product_id}：數量更新要檢查上架與庫存 ------------------------------

def _cart_item_model(quantity):
    return SimpleNamespace(id=3, user_id=1, product_id=5, quantity=quantity)


@pytest.mark.asyncio
async def test_update_quantity_within_stock():
    with patch("app.services.cart.product_repo.get_snapshot", AsyncMock(return_value=product(stock_quantity=10))), \
         patch("app.services.cart.cart_repo.set_quantity", AsyncMock(return_value=_cart_item_model(4))) as setq:
        item = await cart_service.update_quantity(AsyncMock(), 1, 5, 4)
    setq.assert_awaited_once()
    assert (item.quantity, item.subtotal, item.available) == (4, Decimal("40.00"), True)


@pytest.mark.asyncio
async def test_update_quantity_equal_to_stock_is_allowed():
    with patch("app.services.cart.product_repo.get_snapshot", AsyncMock(return_value=product(stock_quantity=10))), \
         patch("app.services.cart.cart_repo.set_quantity", AsyncMock(return_value=_cart_item_model(10))):
        assert (await cart_service.update_quantity(AsyncMock(), 1, 5, 10)).quantity == 10


@pytest.mark.asyncio
async def test_update_quantity_over_stock_400():
    with patch("app.services.cart.product_repo.get_snapshot", AsyncMock(return_value=product(stock_quantity=10))), \
         patch("app.services.cart.cart_repo.set_quantity", AsyncMock(return_value=_cart_item_model(11))):
        with pytest.raises(HTTPException) as exc:
            await cart_service.update_quantity(AsyncMock(), 1, 5, 11)
    assert (exc.value.status_code, exc.value.detail) == (400, "Insufficient stock")


@pytest.mark.asyncio
async def test_update_quantity_inactive_product_400():
    with patch("app.services.cart.product_repo.get_snapshot", AsyncMock(return_value=product(is_active=False))), \
         patch("app.services.cart.cart_repo.set_quantity", AsyncMock(return_value=_cart_item_model(1))):
        with pytest.raises(HTTPException) as exc:
            await cart_service.update_quantity(AsyncMock(), 1, 5, 1)
    assert (exc.value.status_code, exc.value.detail) == (400, "Product is no longer available")


@pytest.mark.asyncio
async def test_update_quantity_not_in_cart_404_takes_precedence():
    """購物車沒有這個商品時回 404，即使數量也超過庫存、商品也不存在。"""
    with patch("app.services.cart.product_repo.get_snapshot", AsyncMock(return_value=None)), \
         patch("app.services.cart.cart_repo.set_quantity", AsyncMock(return_value=None)):
        with pytest.raises(HTTPException) as exc:
            await cart_service.update_quantity(AsyncMock(), 1, 999, 10**6)
    assert (exc.value.status_code, exc.value.detail) == (404, "Cart item not found")


@pytest.mark.asyncio
async def test_set_quantity_is_single_update_returning():
    from app.repositories import cart as cart_module
    db, conn = _conn_db(None)
    assert await cart_repo.set_quantity(db, 1, 5, 3) is None
    assert conn.execute.await_count == 1
    stmt, params = conn.execute.call_args.args
    assert stmt is cart_module._SET_QUANTITY_STMT
    assert params == {"b_user_id": 1, "b_product_id": 5, "b_quantity": 3}
    # 以實際執行時的參數編譯（bind 參數與欄位同名時，只有帶參數編譯才會拋 CompileError）
    sql = str(stmt.compile(dialect=postgresql.dialect(), column_keys=list(params)))
    assert sql.startswith("UPDATE cart_items SET quantity=%(b_quantity)s")
    assert "WHERE cart_items.user_id = %(b_user_id)s AND cart_items.product_id = %(b_product_id)s" in sql
    assert "RETURNING cart_items.id, cart_items.user_id, cart_items.product_id, cart_items.quantity" in sql


@pytest.mark.asyncio
async def test_add_to_cart_limit_reached_is_400():
    with patch("app.services.cart.product_repo.get_snapshot", AsyncMock(return_value=product())), \
         patch("app.services.cart.cart_repo.add_quantity", AsyncMock(return_value=None)), \
         patch("app.services.cart.get_settings", return_value=SimpleNamespace(CART_MAX_ITEMS=100)):
        with pytest.raises(HTTPException) as exc:
            await cart_service.add_to_cart(AsyncMock(), 1, 5, 1)
    assert exc.value.status_code == 400 and "100 different products" in exc.value.detail


@pytest.mark.asyncio
async def test_cart_items_loaded_with_one_join():
    """一條 SQL（JOIN products），不是 selectinload 的兩條。"""
    db = AsyncMock()
    db.info = {}
    db.execute.return_value = MagicMock()
    db.execute.return_value.scalars.return_value.all.return_value = []
    await cart_repo.get_user_cart_items(db, 1)
    assert db.execute.await_count == 1
    sql = compiled(db.execute.call_args.args[0])
    assert "JOIN products" in sql and "LEFT OUTER" not in sql


@pytest.mark.asyncio
async def test_cart_items_listed_in_insertion_order():
    db = AsyncMock()
    db.info = {}  # AsyncSession.info：記錄待失效的商品快取
    db.execute.return_value = MagicMock()
    db.execute.return_value.scalars.return_value.all.return_value = []
    await cart_repo.get_user_cart_items(db, 1)
    assert compiled(db.execute.call_args.args[0]).rstrip().endswith("ORDER BY cart_items.id")


@pytest.mark.asyncio
async def test_cart_item_response_bytes_identical_to_response_model_path():
    """POST / PUT /cart/items 直接 model_dump_json()，與原本 response_model + JSONResponse 的輸出逐位元組相同。"""
    from fastapi.responses import JSONResponse
    from fastapi.routing import serialize_response
    from fastapi.utils import create_model_field
    from app.schemas.cart import CartItem
    p = product(name='商品 "甲"\n第一', description="d\\e", price=Decimal("0.10"), stock_quantity=3)
    item = SimpleNamespace(id=9, user_id=1, product_id=5, quantity=2)
    with patch("app.services.cart.product_repo.get_snapshot", AsyncMock(return_value=p)), \
         patch("app.services.cart.cart_repo.add_quantity", AsyncMock(return_value=item)):
        result = await cart_service.add_to_cart(AsyncMock(), 1, 5, 2)
    field = create_model_field(name="resp", mode="serialization", type_=CartItem)
    old = JSONResponse(await serialize_response(field=field, response_content=result, is_coroutine=True)).body
    assert result.model_dump_json().encode() == old
