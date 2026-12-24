"""可購買判斷（Product.is_purchasable / can_fulfill / unavailable_reason）：唯一定義與一致性。"""
import itertools
import pathlib
import re

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, insert, literal_column, select
from sqlalchemy.dialects import postgresql

from app.models.product import (
    Product, UNAVAILABLE_INACTIVE, UNAVAILABLE_INSUFFICIENT_STOCK,
)
from app.schemas.product import ProductUpdate

ACTIVE = [True, False]
STOCK = [0, 1, 5]
QTY = [1, 5, 6]


def _p(active, stock):
    return Product(id=1, name="p", price=1, is_active=active, stock_quantity=stock, seller_id=1)


@pytest.mark.parametrize("active,stock,qty", list(itertools.product(ACTIVE, STOCK, QTY)))
def test_python_truth_table(active, stock, qty):
    p = _p(active, stock)
    assert p.is_purchasable is active
    assert bool(p.can_fulfill(qty)) is (active and stock >= qty)
    expected = None if active and stock >= qty else (
        UNAVAILABLE_INACTIVE if not active else UNAVAILABLE_INSUFFICIENT_STOCK)
    assert p.unavailable_reason(qty) == expected


def _sql(expr):
    return str(expr.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_sql_forms():
    assert _sql(Product.is_purchasable) == "products.is_active = true"
    assert _sql(Product.can_fulfill(3)) == "products.is_active = true AND products.stock_quantity >= 3"
    # quantity 也可以是 SQL 欄位（扣庫存的 UPDATE … FROM (VALUES …) 使用）
    assert _sql(Product.can_fulfill(literal_column("v.qty"))) == \
        "products.is_active = true AND products.stock_quantity >= v.qty"


def test_python_and_sql_agree_on_every_combination():
    """同一個 hybrid 在 Python 與 SQL 兩邊的結果必須完全相同（以 SQLite 執行 SQL 形式）。"""
    engine = create_engine("sqlite://")
    Product.__table__.create(engine)
    rows = [dict(id=i, name="p", price=1, is_active=a, stock_quantity=s, seller_id=1)
            for i, (a, s) in enumerate(itertools.product(ACTIVE, STOCK), start=1)]
    with engine.begin() as conn:
        conn.execute(insert(Product.__table__), rows)
        sql_purchasable = set(conn.execute(select(Product.id).where(Product.is_purchasable)).scalars())
        py_purchasable = {r["id"] for r in rows if _p(r["is_active"], r["stock_quantity"]).is_purchasable}
        assert sql_purchasable == py_purchasable
        for q in QTY:
            sql_ok = set(conn.execute(select(Product.id).where(Product.can_fulfill(q))).scalars())
            py_ok = {r["id"] for r in rows if _p(r["is_active"], r["stock_quantity"]).can_fulfill(q)}
            assert sql_ok == py_ok, q


def test_columns_are_not_nullable():
    """NULL 會讓 Python 端拋 TypeError、SQL 端靜默為 false：DB 層禁止（migration 0005）。"""
    cols = Product.__table__.c
    assert not cols.stock_quantity.nullable and str(cols.stock_quantity.server_default.arg) == "0"
    assert not cols.is_active.nullable and str(cols.is_active.server_default.arg) == "true"


ROOT = pathlib.Path(__file__).resolve().parents[1] / "app"
# 判斷「能不能買」的地方：只能透過 Product 上的共用判斷，不可直接讀 is_active / 比較 stock_quantity
GUARDED = [*sorted((ROOT / "services").glob("*.py")), ROOT / "repositories" / "cart.py"]
# 帳號的 is_active（User / user / actor）與商品無關
FORBIDDEN = re.compile(r"(?<!\bUser)(?<!\buser)(?<!\bactor)\.is_active\b|stock_quantity\s*(<|>|<=|>=)|(<|>|<=|>=)\s*\w+\.stock_quantity")


@pytest.mark.parametrize("path", GUARDED, ids=lambda p: str(p.relative_to(ROOT)))
def test_services_do_not_reimplement_purchasability(path):
    offending = [f"{path.name}:{n}: {line.strip()}" for n, line in enumerate(path.read_text().splitlines(), 1)
                 if FORBIDDEN.search(line) and not line.lstrip().startswith("#")]
    assert not offending, "請改用 Product.is_purchasable / can_fulfill / unavailable_reason：\n" + "\n".join(offending)


@pytest.mark.parametrize("field", ["name", "price", "stock_quantity", "is_active"])
def test_product_update_rejects_explicit_null(field):
    with pytest.raises(ValidationError):
        ProductUpdate(**{field: None})


def test_product_update_omitted_and_nullable_fields_still_work():
    assert ProductUpdate(stock_quantity=3).model_dump(exclude_unset=True) == {"stock_quantity": 3}
    assert ProductUpdate(description=None).model_dump(exclude_unset=True) == {"description": None}
    assert ProductUpdate().model_dump(exclude_unset=True) == {}
