"""商品快取（cache-aside + singleflight + 負快取 + commit 後失效）與 keyset cursor。"""
import asyncio
import json
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from collections import namedtuple
from contextlib import asynccontextmanager
from app.models.product import Product as ProductModel
from app.routers import products as products_router
from app.schemas.product import PRODUCT_FIELDS, Product, product_json, products_json
from app.services import product_cache as pc


class FakeRedis:
    """行為比照 app 的快取 client：寫入 bytes，讀回 str（decode_responses=True）。"""
    def __init__(self, fail: bool = False):
        self.data, self.ttl, self.fail = {}, {}, fail
        self.deleted = []

    def _check(self):
        if self.fail:
            raise RedisConnectionError("down")

    async def get(self, key):
        self._check()
        v = self.data.get(key)
        return v.decode() if isinstance(v, bytes) else v

    async def set(self, key, value, ex=None):
        self._check()
        self.data[key], self.ttl[key] = value, ex

    async def delete(self, *keys):
        self._check()
        self.deleted.extend(keys)
        for k in keys:
            self.data.pop(k, None)


@pytest.fixture
def redis():
    r = FakeRedis()
    with patch.object(pc, "redis_cache_client", r):
        yield r


# ---- cursor ----------------------------------------------------------------

@pytest.mark.parametrize("last_id", [0, 1, 20, 99_999, 2**63 - 1])
def test_cursor_round_trip(last_id):
    c = pc.encode_cursor(last_id)
    assert "=" not in c and "/" not in c and "+" not in c   # URL-safe、不需再編碼
    assert pc.decode_cursor(c) == last_id


@pytest.mark.parametrize("bad", ["", "!!!", "aWQ6", "aWQ6LTE", "Zm9vOjE", "aWQ6MWE", "x" * 65,
                                 pc.encode_cursor(1)[:-1] + "@", "aWQ6wrI"])
def test_malformed_cursor_rejected(bad):
    # aWQ6 = "id:"，aWQ6LTE = "id:-1"，Zm9vOjE = "foo:1"，aWQ6MWE = "id:1a"，aWQ6wrI = "id:²"
    with pytest.raises(ValueError):
        pc.decode_cursor(bad)


def test_cursor_out_of_range_rejected():
    import base64
    c = base64.urlsafe_b64encode(f"id:{2**63}".encode()).decode().rstrip("=")
    with pytest.raises(ValueError):
        pc.decode_cursor(c)


# ---- 詳情 ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_detail_miss_then_hit(redis):
    loader = AsyncMock(return_value=b'{"id":1}')
    assert await pc.get_product_json(1, loader) == (b'{"id":1}', "MISS")
    assert await pc.get_product_json(1, loader) == (b'{"id":1}', "HIT")
    loader.assert_awaited_once()
    assert 24 <= redis.ttl["product:1"] <= 36          # 30 s ± 20% jitter


@pytest.mark.asyncio
async def test_missing_product_is_negatively_cached(redis):
    loader = AsyncMock(return_value=None)
    assert await pc.get_product_json(404, loader) == (None, "MISS")
    assert await pc.get_product_json(404, loader) == (None, "HIT")
    loader.assert_awaited_once()
    assert redis.data["product:404"] == pc.NEGATIVE and redis.ttl["product:404"] == 10


@pytest.mark.asyncio
async def test_concurrent_misses_hit_db_once(redis):
    """cache stampede：熱門商品失效瞬間 100 個併發請求，同一個 worker 內只查一次 DB。"""
    calls = 0

    async def slow_loader():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return b'{"id":5}'

    results = await asyncio.gather(*(pc.get_product_json(5, slow_loader) for _ in range(100)))
    assert calls == 1
    assert all(body == b'{"id":5}' for body, _ in results)
    assert not pc._inflight


@pytest.mark.asyncio
async def test_singleflight_propagates_loader_error_to_all_waiters(redis):
    async def boom():
        await asyncio.sleep(0.01)
        raise RuntimeError("db down")

    results = await asyncio.gather(*(pc.get_product_json(6, boom) for _ in range(5)), return_exceptions=True)
    assert all(isinstance(r, RuntimeError) for r in results)
    assert "product:6" not in redis.data and not pc._inflight
    # 下一次請求重新查 DB，不會被卡住
    assert await pc.get_product_json(6, AsyncMock(return_value=b"{}")) == (b"{}", "MISS")


@pytest.mark.asyncio
async def test_redis_down_falls_back_to_db():
    with patch.object(pc, "redis_cache_client", FakeRedis(fail=True)):
        loader = AsyncMock(return_value=b'{"id":1}')
        assert await pc.get_product_json(1, loader) == (b'{"id":1}', "MISS")
        assert await pc.get_list_json("plist:x", AsyncMock(return_value=(b"[]", None))) == (b"[]", None, "MISS")
        await pc.invalidate_products([1])   # 失效失敗只記錄，不丟例外


@pytest.mark.asyncio
async def test_cache_disabled_bypasses_redis(redis):
    with patch.object(pc._settings, "PRODUCT_CACHE_ENABLED", False):
        loader = AsyncMock(return_value=b"{}")
        assert await pc.get_product_json(1, loader) == (b"{}", "BYPASS")
        assert await pc.get_product_json(1, loader) == (b"{}", "BYPASS")
    assert loader.await_count == 2 and not redis.data


# ---- 失效 ------------------------------------------------------------------

def _session():
    s = Session(create_engine("sqlite://"))
    s.execute(text("select 1"))     # 開啟交易
    return s


@pytest.mark.asyncio
async def test_marked_products_invalidated_after_commit(redis):
    redis.data.update({"product:1": b"old", "product:2": pc.NEGATIVE, "product:3": b"keep"})
    s = _session()
    pc.mark_products_changed(s, [2, 1])
    pc.mark_products_changed(s, [1])
    s.commit()
    await pc.invalidate_marked(s)
    assert redis.deleted == ["product:1", "product:2"]
    assert redis.data == {"product:3": b"keep"}
    await pc.invalidate_marked(s)   # 已清空，不會重複刪除
    assert redis.deleted == ["product:1", "product:2"]


@pytest.mark.asyncio
async def test_rollback_discards_marked_products(redis):
    s = _session()
    pc.mark_products_changed(s, [1])
    s.rollback()
    await pc.invalidate_marked(s)
    assert redis.deleted == []


@pytest.mark.asyncio
async def test_stock_changes_mark_products():
    from app.repositories.product import product_repo
    s = SimpleNamespace(info={}, execute=AsyncMock())
    s.execute.return_value.all = lambda: [(3, 8), (9, 0)]
    s.connection = AsyncMock(return_value=s)
    await product_repo.decrease_stock_bulk(s, {9: 1, 3: 2})
    await product_repo.increase_stock_bulk(s, {4: 1})
    await product_repo.increase_stock(s, 5, 1)
    assert s.info[pc._CHANGED_KEY] == {3, 9, 4, 5}


# ---- 列表 ------------------------------------------------------------------

def test_list_cache_key_distinguishes_params_and_is_bounded():
    keys = {pc.list_cache_key(cursor=c, skip=s, limit=l, category=cat)
            for c in (None, "aWQ6MjA") for s in (0, 20) for l in (20, 50) for cat in (None, "", "a", "a|s=1")}
    assert len(keys) == 2 * 2 * 2 * 3   # None 與 "" 都是「不過濾」
    assert all(k.startswith("plist:") and len(k) == 6 + 32 for k in keys)


@pytest.mark.asyncio
async def test_list_cache_stores_next_cursor(redis):
    loader = AsyncMock(return_value=(b'[{"id":20}]', "aWQ6MjA"))
    assert await pc.get_list_json("plist:k", loader) == (b'[{"id":20}]', "aWQ6MjA", "MISS")
    assert await pc.get_list_json("plist:k", loader) == (b'[{"id":20}]', "aWQ6MjA", "HIT")
    loader2 = AsyncMock(return_value=(b"[]", None))
    await pc.get_list_json("plist:last", loader2)
    assert await pc.get_list_json("plist:last", loader2) == (b"[]", None, "HIT")


# ---- 路由 ------------------------------------------------------------------

def _product(i, **kw):
    fields = dict(id=i, name=f"商品 {i}", description=None, price=Decimal("12.50"), stock_quantity=5,
                  category="c", image_url=None, seller_id=1, is_active=True,
                  created_at=datetime(2026, 1, 1), updated_at=None)
    fields.update(kw)
    return ProductModel(**fields)


# Core 查詢回傳的 row：依 PRODUCT_FIELDS 順序、可用屬性取值（同 sqlalchemy Row）
_Row = namedtuple("_Row", PRODUCT_FIELDS)


def _row(i, **kw):
    p = _product(i, **kw)
    return _Row(*(getattr(p, f) for f in PRODUCT_FIELDS))


@asynccontextmanager
async def _fake_connection():
    yield object()


@pytest_asyncio.fixture
async def api(redis):
    app = FastAPI()
    app.include_router(products_router.router, prefix="/api/v1")
    with patch.object(products_router, "read_connection", _fake_connection), \
         patch("app.db_replica.read_connection", _fake_connection):
        async with AsyncClient(app=app, base_url="http://test") as c:
            yield c


def test_core_json_is_byte_identical_to_schema_serialization():
    """Core rows → JSON 與原本 ORM 物件 → Product schema 的輸出逐位元組相同（price 字串、中文不轉義、欄位順序）。"""
    for kw in ({}, {"description": "說明 \"引號\"\n換行", "image_url": "http://x/1.jpg", "price": Decimal("0.10")},
               {"category": None, "stock_quantity": 0}):
        p = _product(7, **kw)
        assert product_json(_row(7, **kw)) == Product.model_validate(p).model_dump_json().encode()
    rows = [_row(1), _row(2, description="d")]
    assert json.loads(products_json(rows)) == [json.loads(Product.model_validate(_product(1)).model_dump_json()),
                                               json.loads(Product.model_validate(_product(2, description="d")).model_dump_json())]


def test_public_fields_match_schema():
    assert PRODUCT_FIELDS == tuple(Product.model_fields)
    assert set(PRODUCT_FIELDS) <= set(ProductModel.__table__.c.keys())


@pytest.mark.asyncio
async def test_detail_route_caches_and_matches_schema_serialization(api):
    p = _product(7)
    with patch.object(products_router.product_repo, "get_active_row", AsyncMock(return_value=_row(7))) as get:
        r1 = await api.get("/api/v1/products/7")
        r2 = await api.get("/api/v1/products/7")
    assert (r1.status_code, r1.headers["x-cache"]) == (200, "MISS")
    assert (r2.status_code, r2.headers["x-cache"]) == (200, "HIT")
    get.assert_awaited_once()
    assert r1.content == r2.content
    # 快取的 bytes 與原本 response_model 的輸出一致（price 仍為字串、中文不轉義）
    assert r1.content == Product.model_validate(p).model_dump_json().encode()
    assert r1.json()["price"] == "12.50" and "商品 7" in r1.text


@pytest.mark.asyncio
async def test_detail_route_404_for_inactive_and_missing(api):
    # get_active_row 只回傳上架商品：下架與不存在都是 None
    with patch.object(products_router.product_repo, "get_active_row", AsyncMock(side_effect=[None, None])):
        assert (await api.get("/api/v1/products/8")).status_code == 404
        assert (await api.get("/api/v1/products/9")).status_code == 404
        r = await api.get("/api/v1/products/8")    # 負快取命中，不再查 DB
    assert (r.status_code, r.headers["x-cache"]) == (404, "HIT")
    assert r.json() == {"detail": "Product not found"}
    assert (await api.get("/api/v1/products/0")).status_code == 422
    assert (await api.get(f"/api/v1/products/{2**63}")).status_code == 422


@pytest.mark.asyncio
async def test_list_route_keyset_pagination(api):
    page = [_row(i) for i in (1, 2)]
    repo = AsyncMock(side_effect=[page, [_row(3)]])
    with patch.object(products_router.product_repo, "list_active_rows", repo):
        r1 = await api.get("/api/v1/products/", params={"limit": 2, "category": "c"})
        nxt = r1.headers["x-next-cursor"]
        assert r1.headers["link"] == f'</api/v1/products/?limit=2&category=c&cursor={nxt}>; rel="next"'
        r2 = await api.get("/api/v1/products/", params={"limit": 2, "category": "c", "cursor": nxt})
    assert [p["id"] for p in r1.json()] == [1, 2] and [p["id"] for p in r2.json()] == [3]
    assert repo.await_args_list[1].kwargs["after_id"] == 2
    assert "x-next-cursor" not in r2.headers and "link" not in r2.headers   # 最後一頁


@pytest.mark.asyncio
async def test_list_route_cache_and_search_bypass(api):
    repo = AsyncMock(return_value=[_row(1)])
    with patch.object(products_router.product_repo, "list_active_rows", repo):
        assert (await api.get("/api/v1/products/")).headers["x-cache"] == "MISS"
        assert (await api.get("/api/v1/products/")).headers["x-cache"] == "HIT"
        assert (await api.get("/api/v1/products/", params={"search": "x"})).headers["x-cache"] == "BYPASS"
        assert (await api.get("/api/v1/products/", params={"search": "x"})).headers["x-cache"] == "BYPASS"
    assert repo.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("params, code", [
    ({"cursor": "!!!"}, 400),
    ({"cursor": pc.encode_cursor(5), "skip": 20}, 400),
    ({"skip": 10_001}, 422),
    ({"skip": -1}, 422),
    ({"limit": 0}, 422),
    ({"limit": 101}, 422),
    ({"cursor": "x" * 65}, 422),
])
async def test_list_route_rejects_bad_paging(api, params, code):
    with patch.object(products_router.product_repo, "list_active_rows", AsyncMock(return_value=[])):
        assert (await api.get("/api/v1/products/", params=params)).status_code == code


# ---- repository：Core 敘述 ---------------------------------------------------

def _pg_sql(stmt) -> str:
    from sqlalchemy.dialects import postgresql
    return " ".join(str(stmt.compile(dialect=postgresql.dialect())).split())


@pytest.mark.parametrize("flags", [(a, c, s, k) for a in (0, 1) for c in (0, 1) for s in (0, 1) for k in (0, 1)])
def test_list_statements_are_prebuilt_and_cacheable(flags):
    from app.repositories import product as repo_module
    stmt = repo_module._list_stmt(*map(bool, flags))
    assert stmt is repo_module._list_stmt(*map(bool, flags))       # 每種條件組合只建一次
    assert stmt._generate_cache_key() is not None
    sql = _pg_sql(stmt)
    assert sql.startswith("SELECT products.name, products.description, products.price")
    assert "products.is_active = true" in sql and "LIMIT %(limit)s" in sql
    assert ("ORDER BY products.id + %(id_1)s" in sql) == bool(flags[2])   # 搜尋：id + 0 讓 planner 走 trigram index
    assert ("OFFSET %(skip)s" in sql) == bool(flags[3])


@pytest.mark.asyncio
async def test_list_active_rows_binds_values():
    from app.repositories.product import product_repo
    conn = AsyncMock()
    conn.execute.return_value = SimpleNamespace(all=lambda: ["r"])
    assert await product_repo.list_active_rows(conn, limit=20, category="c", search="ab%", after_id=5) == ["r"]
    stmt, params = conn.execute.await_args.args
    assert params == {"limit": 20, "after_id": 5, "category": "c", "pattern": "%ab%%"}
    sql = _pg_sql(stmt)
    assert "products.id > %(after_id)s" in sql and "products.category = %(category)s" in sql
    assert "products.name ILIKE %(pattern)s OR products.description ILIKE %(pattern)s" in sql


@pytest.mark.asyncio
async def test_get_active_row_only_active():
    from app.repositories import product as repo_module
    conn = AsyncMock()
    conn.execute.return_value = SimpleNamespace(first=lambda: None)
    assert await repo_module.product_repo.get_active_row(conn, 9) is None
    stmt, params = conn.execute.await_args.args
    assert stmt is repo_module._DETAIL_STMT and params == {"product_id": 9}
    assert "products.id = %(product_id)s AND products.is_active = true" in _pg_sql(stmt)
    assert stmt._generate_cache_key() is not None
