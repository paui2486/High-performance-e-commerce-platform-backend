"""秒殺：搶購結果對應、售完快取、建立活動驗證、worker 去重 / 放回名額 / ack、結算。"""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from app.models.user import UserRole
from app.schemas.flash_sale import FlashPurchase, FlashSaleCreate
from app.services import flash_sale as fs

NOW = datetime.now(timezone.utc)


def _sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect())).replace("\n", " ")


class _Result:
    def __init__(self, first=None, rows=None, scalar=None, scalars=None):
        self._first, self._rows, self._scalar, self._scalars = first, rows or [], scalar, scalars or []

    def first(self):
        return self._first

    def all(self):
        return self._rows

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return MagicMock(all=lambda: self._scalars)


class _Pipe:
    def __init__(self, calls):
        self.calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __getattr__(self, name):
        def rec(*args, **kwargs):
            self.calls.append((name, args, kwargs))
        return rec

    async def execute(self):
        return []


class _Redis:
    def __init__(self, values=None):
        self.calls, self.values = [], values or {}

    def pipeline(self, transaction=True):
        return _Pipe(self.calls)

    async def get(self, k):
        return self.values.get(k)


def _factory(db):
    @asynccontextmanager
    async def factory():
        yield db
    return factory


@pytest.fixture(autouse=True)
def _clear_caches():
    fs._sold_out_until.clear()
    fs._sale_cache.clear()
    yield
    fs._sold_out_until.clear()
    fs._sale_cache.clear()


# ---- 搶購 ---------------------------------------------------------------------

BODY = FlashPurchase(shipping_address="Taipei")


@pytest.mark.asyncio
@pytest.mark.parametrize("code,http,detail", [
    (-1, 410, "Sold out"),
    (-2, 409, "Already purchased in this flash sale"),
    (-3, 404, "Flash sale not found"),
    (-4, 409, "Flash sale has not started"),
    (-5, 410, "Flash sale has ended"),
])
async def test_purchase_error_codes(code, http, detail):
    with patch.object(fs, "_purchase_script", AsyncMock(return_value=[code, 0])):
        with pytest.raises(HTTPException) as exc:
            await fs.flash_sale_service.purchase(1, 7, BODY)
    assert (exc.value.status_code, exc.value.detail) == (http, detail)
    # 只有售完會進本地快取
    assert (1 in fs._sold_out_until) == (code == -1)


@pytest.mark.asyncio
async def test_purchase_accepted_passes_keys_and_args():
    script = AsyncMock(return_value=[1, 5])
    with patch.object(fs, "_purchase_script", script):
        rid = await fs.flash_sale_service.purchase(3, 7, FlashPurchase(shipping_address="addr", notes="n"))
    assert len(rid) == 32
    kw = script.await_args.kwargs
    assert kw["keys"] == ["fs:3:meta", "fs:3:stock", "fs:3:buyers", "fs:3:inflight", "fs:stream", f"fs:res:{rid}"]
    assert kw["args"][:5] == [7, 3, rid, "addr", "n"]
    assert 3 not in fs._sold_out_until


@pytest.mark.asyncio
async def test_last_slot_sets_sold_out_cache_and_skips_redis():
    script = AsyncMock(return_value=[1, 0])
    with patch.object(fs, "_purchase_script", script):
        await fs.flash_sale_service.purchase(3, 7, BODY)          # 拿到最後一個名額
        with pytest.raises(HTTPException) as exc:
            await fs.flash_sale_service.purchase(3, 8, BODY)
    assert exc.value.status_code == 410
    assert script.await_count == 1                                 # 第二次沒有問 Redis


@pytest.mark.asyncio
async def test_expired_sold_out_cache_asks_redis_again():
    fs._sold_out_until[3] = 0.0                                    # 已過期
    script = AsyncMock(return_value=[1, 4])                        # 有名額被放回
    with patch.object(fs, "_purchase_script", script):
        await fs.flash_sale_service.purchase(3, 7, BODY)
    assert script.await_count == 1


@pytest.mark.asyncio
async def test_purchase_redis_error_is_503():
    from redis.exceptions import ConnectionError
    with patch.object(fs, "_purchase_script", AsyncMock(side_effect=ConnectionError("down"))):
        with pytest.raises(HTTPException) as exc:
            await fs.flash_sale_service.purchase(3, 7, BODY)
    assert exc.value.status_code == 503 and exc.value.headers["Retry-After"] == "1"


# ---- 搶購結果 -------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("value,expected", [
    ("pending:7", {"status": "pending"}),
    ("confirmed:7:11:22", {"status": "confirmed", "order_id": 11, "checkout_id": 22}),
    ("failed:7:sale_closed", {"status": "failed", "reason": "sale_closed"}),
])
async def test_get_reservation_owner(value, expected):
    with patch.object(fs, "redis_client", _Redis({"fs:res:r1": value})):
        r = await fs.flash_sale_service.get_reservation("r1", 7)
    assert r.model_dump(exclude_none=True) == {"reservation_id": "r1", **expected}


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "pending:8", "confirmed:8:11:22"])
async def test_get_reservation_missing_or_other_user_is_404(value):
    with patch.object(fs, "redis_client", _Redis({"fs:res:r1": value} if value else {})):
        with pytest.raises(HTTPException) as exc:
            await fs.flash_sale_service.get_reservation("r1", 7)
    assert exc.value.status_code == 404


# ---- 建立活動 -------------------------------------------------------------------

def _create(**kw):
    data = dict(product_id=5, price=Decimal("199"), quota=100,
                starts_at=NOW + timedelta(minutes=1), ends_at=NOW + timedelta(hours=1))
    data.update(kw)
    return FlashSaleCreate(**data)


SELLER = SimpleNamespace(id=1, role=UserRole.SELLER)
ADMIN = SimpleNamespace(id=9, role=UserRole.ADMIN)


def test_schema_requires_timezone_and_window():
    with pytest.raises(ValidationError):
        _create(starts_at=datetime(2030, 1, 1), ends_at=datetime(2030, 1, 2))
    with pytest.raises(ValidationError):
        _create(ends_at=NOW)                                       # ends <= starts
    with pytest.raises(ValidationError):
        _create(quota=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("kw,detail", [
    ({"starts_at": NOW - timedelta(hours=2), "ends_at": NOW - timedelta(hours=1)}, "ends_at must be in the future"),
    ({"ends_at": NOW + timedelta(days=30)}, "cannot last longer"),
    ({"quota": 10 ** 7}, "quota cannot exceed"),
])
async def test_create_sale_validation(kw, detail):
    db = AsyncMock()
    with pytest.raises(HTTPException) as exc:
        await fs.flash_sale_service.create_sale(db, SELLER, _create(**kw))
    assert exc.value.status_code == 400 and detail in exc.value.detail
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("user,product,http,detail", [
    (SELLER, None, 404, "Product not found"),
    (SELLER, SimpleNamespace(seller_id=2, is_purchasable=True, stock_quantity=500), 404, "Product not found"),
    (SELLER, SimpleNamespace(seller_id=1, is_purchasable=False, stock_quantity=500), 400, "Product is not available"),
    (ADMIN, SimpleNamespace(seller_id=2, is_purchasable=True, stock_quantity=50), 400, "Insufficient stock"),
])
async def test_create_sale_reserve_failures(user, product, http, detail):
    db = AsyncMock()
    db.execute.return_value = _Result(first=None)
    db.get.return_value = product
    with pytest.raises(HTTPException) as exc:
        await fs.flash_sale_service.create_sale(db, user, _create())
    assert exc.value.status_code == http and detail in exc.value.detail
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_create_sale_reserves_stock_and_inits_redis():
    db = AsyncMock()
    db.info = {}
    db.add = MagicMock()
    db.execute.return_value = _Result(first=SimpleNamespace(seller_id=1))

    async def flush():
        db.add.call_args.args[0].id = 42
    db.flush.side_effect = flush
    init = AsyncMock()
    with patch.object(fs, "init_sale_keys", init):
        sale = await fs.flash_sale_service.create_sale(db, SELLER, _create())

    stmt = _sql(db.execute.await_args.args[0])
    assert stmt.startswith("UPDATE products SET stock_quantity=(products.stock_quantity -")
    assert "products.seller_id =" in stmt and "RETURNING products.seller_id" in stmt
    assert sale.price == Decimal("199.00") and str(sale.price) == "199.00"
    assert (sale.quota, sale.sold, sale.seller_id) == (100, 0, 1)
    assert init.await_args.args[1:3] == (42, 100)


@pytest.mark.asyncio
async def test_create_sale_admin_not_restricted_to_own_products():
    db = AsyncMock()
    db.info = {}
    db.add = MagicMock()
    db.execute.return_value = _Result(first=SimpleNamespace(seller_id=2))
    with patch.object(fs, "init_sale_keys", AsyncMock()):
        sale = await fs.flash_sale_service.create_sale(db, ADMIN, _create())
    assert "products.seller_id =" not in _sql(db.execute.await_args.args[0])
    assert sale.seller_id == 2                                     # 活動屬於商品的賣家


@pytest.mark.asyncio
async def test_create_sale_redis_error_is_503():
    from redis.exceptions import ConnectionError
    db = AsyncMock()
    db.info = {}
    db.add = MagicMock()
    db.execute.return_value = _Result(first=SimpleNamespace(seller_id=1))
    with patch.object(fs, "init_sale_keys", AsyncMock(side_effect=ConnectionError("x"))):
        with pytest.raises(HTTPException) as exc:
            await fs.flash_sale_service.create_sale(db, SELLER, _create())
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_init_sale_keys_writes_meta_last():
    r = _Redis()
    await fs.init_sale_keys(r, 4, 10, NOW, NOW + timedelta(seconds=1))
    assert [c[0] for c in r.calls] == ["set", "hset"]
    assert r.calls[0][1] == ("fs:4:stock", 10)


# ---- worker：單場活動 ------------------------------------------------------------

def _e(rid, user, sale=1, entry_id=None):
    return fs.Entry(entry_id=entry_id or f"{rid}-0", rid=rid, user_id=user, sale_id=sale, address="a", notes=None)


def _sale_db(existing=(), claimed=SimpleNamespace(sold=1), sale=SimpleNamespace(id=1, product_id=5)):
    db = AsyncMock()
    results = [_Result(scalar=sale), _Result(rows=list(existing))]
    if claimed is not ...:
        results.append(_Result(first=claimed))
    db.execute.side_effect = results
    db.get.return_value = SimpleNamespace(id=5, name="p")
    return db


@pytest.mark.asyncio
async def test_process_sale_creates_orders_with_conditional_update():
    db = _sale_db()
    create = AsyncMock(return_value={7: (100, 200), 8: (101, 201)})
    with patch.object(fs.order_repo, "create_flash_orders", create):
        out = await fs._process_sale(db, 1, [_e("a", 7), _e("b", 8)])
    assert out == {"a": ("confirmed", 100, 200), "b": ("confirmed", 101, 201)}
    upd = db.execute.await_args_list[2].args[0]
    sql = _sql(upd)
    assert sql.startswith("UPDATE flash_sales SET sold=(flash_sales.sold +")
    assert "flash_sales.finalized_at IS NULL" in sql
    assert "<= flash_sales.quota" in sql
    assert 2 in upd.compile().params.values()
    assert [e.rid for e in create.await_args.args[3]] == ["a", "b"]
    assert create.await_args.args[4] == "fs-"


@pytest.mark.asyncio
async def test_process_sale_same_user_twice_in_batch():
    db = _sale_db()
    create = AsyncMock(return_value={7: (100, 200)})
    with patch.object(fs.order_repo, "create_flash_orders", create):
        out = await fs._process_sale(db, 1, [_e("a", 7), _e("a", 7, entry_id="x-1"), _e("b", 7)])
    # 同一 reservation 重送：只處理一次；同一人另一個 reservation：失敗（呼叫端放回名額）
    assert out == {"a": ("confirmed", 100, 200), "b": ("failed", "duplicate")}
    assert len(create.await_args.args[3]) == 1


@pytest.mark.asyncio
async def test_process_sale_redelivery_reports_existing_order():
    # worker 在 commit 後、ack 前掛掉 → 同一筆再投遞：回報既有訂單，不再建單
    db = _sale_db(existing=[(7, 100, 200, "fs-a"), (8, 101, 201, "fs-old")], claimed=...)
    create = AsyncMock()
    with patch.object(fs.order_repo, "create_flash_orders", create):
        out = await fs._process_sale(db, 1, [_e("a", 7), _e("b", 8)])
    assert out == {"a": ("duplicate", 100, 200), "b": ("failed", "duplicate")}
    create.assert_not_awaited()
    assert db.execute.await_count == 2                             # 沒有 UPDATE sold


@pytest.mark.asyncio
async def test_process_sale_closed():
    db = _sale_db(claimed=None)
    create = AsyncMock()
    with patch.object(fs.order_repo, "create_flash_orders", create):
        out = await fs._process_sale(db, 1, [_e("a", 7)])
    assert out == {"a": ("failed", "sale_closed")}
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_sale_not_found():
    db = AsyncMock()
    db.execute.return_value = _Result(scalar=None)
    out = await fs._process_sale(db, 1, [_e("a", 7), _e("b", 8)])
    assert out == {"a": ("failed", "sale_not_found"), "b": ("failed", "sale_not_found")}


# ---- worker：整批 ----------------------------------------------------------------

def test_parse_entry():
    e = fs.parse_entry("1-0", {"rid": "r", "user": "7", "sale": "3", "addr": "a", "notes": ""})
    assert e == fs.Entry("1-0", "r", 7, 3, "a", None)
    assert fs.parse_entry("1-0", {"rid": "r", "user": "x", "sale": "3", "addr": "a"}) is None
    assert fs.parse_entry("1-0", {"rid": "r"}) is None
    assert fs.parse_entry("1-0", None) is None                     # entry 已被刪除


@pytest.mark.asyncio
async def test_process_entries_reports_releases_and_acks():
    db = AsyncMock()
    redis = _Redis()
    raw = [
        ("1-0", {"rid": "a", "user": "7", "sale": "1", "addr": "x"}),
        ("2-0", {"rid": "b", "user": "8", "sale": "1", "addr": "x"}),
        ("3-0", {"rid": "c", "user": "9", "sale": "2", "addr": "x"}),
        ("4-0", {"bad": "1"}),
    ]

    async def process(db_, sale_id, entries):
        return {1: {"a": ("confirmed", 100, 200), "b": ("failed", "duplicate")},
                2: {"c": ("duplicate", 300, 400)}}[sale_id]
    with patch.object(fs, "_process_sale", side_effect=process) as p:
        counts = await fs.process_entries(_factory(db), redis, raw)

    assert [c.args[1] for c in p.await_args_list] == [1, 2]
    db.commit.assert_awaited_once()
    assert counts == {"confirmed": 1, "failed": 1, "duplicate": 1}
    calls = [(n, a) for n, a, _ in redis.calls]
    assert ("set", ("fs:res:a", "confirmed:7:100:200")) in calls
    assert ("set", ("fs:res:b", "failed:8:duplicate")) in calls
    assert ("set", ("fs:res:c", "confirmed:9:300:400")) in calls
    # 只有失敗的放回名額與買家資格
    assert [a for n, a in calls if n in ("srem", "incr")] == [("fs:1:buyers", 8), ("fs:1:stock",)]
    assert sorted(a for n, a in calls if n == "decr") == [("fs:1:inflight",), ("fs:1:inflight",), ("fs:2:inflight",)]
    # 全部 ack + 刪除，包含格式錯誤的
    assert ("xack", ("fs:stream", "fs-workers", "1-0", "2-0", "3-0", "4-0")) in calls
    assert ("xdel", ("fs:stream", "1-0", "2-0", "3-0", "4-0")) in calls
    assert calls[-1][0] == "xdel"                                  # ack 在回報之後


@pytest.mark.asyncio
async def test_process_entries_db_error_acks_nothing():
    db = AsyncMock()
    redis = _Redis()
    raw = [("1-0", {"rid": "a", "user": "7", "sale": "1", "addr": "x"})]
    with patch.object(fs, "_process_sale", AsyncMock(side_effect=RuntimeError("db down"))):
        with pytest.raises(RuntimeError):
            await fs.process_entries(_factory(db), redis, raw)
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()
    assert redis.calls == []


# ---- 結算 --------------------------------------------------------------------

@pytest.mark.asyncio
async def test_finalize_skips_inflight_and_returns_unsold():
    select_db = AsyncMock()
    select_db.execute.return_value = _Result(scalars=[1, 2])
    upd_db = AsyncMock()
    upd_db.info = {}
    upd_db.execute.return_value = _Result(first=SimpleNamespace(product_id=5, quota=100, sold=30,
                                                                returned_quantity=70))
    dbs = iter([select_db, upd_db])

    @asynccontextmanager
    async def factory():
        yield next(dbs)
    redis = _Redis({"fs:1:inflight": "3", "fs:2:inflight": "0"})
    restock = AsyncMock()
    with patch.object(fs.product_repo, "increase_stock_bulk", restock), \
            patch.object(fs, "invalidate_marked", AsyncMock()):
        done = await fs.finalize_ended_sales(factory, redis, 30)

    assert done == 1
    sql = _sql(upd_db.execute.await_args.args[0])
    assert "returned_quantity=(flash_sales.quota - flash_sales.sold)" in sql
    assert "flash_sales.finalized_at IS NULL" in sql
    assert restock.await_args.args[1] == {5: 70}
    upd_db.commit.assert_awaited_once()
    # 只對結算的活動設定 key 到期
    assert {a[0] for n, a, _ in redis.calls if n == "expire"} == {
        "fs:2:meta", "fs:2:stock", "fs:2:buyers", "fs:2:inflight", "fs:2:subs", "fs:2:warmed"}


@pytest.mark.asyncio
async def test_finalize_already_finalized_by_other():
    select_db = AsyncMock()
    select_db.execute.return_value = _Result(scalars=[2])
    upd_db = AsyncMock()
    upd_db.execute.return_value = _Result(first=None)
    dbs = iter([select_db, upd_db])

    @asynccontextmanager
    async def factory():
        yield next(dbs)
    restock = AsyncMock()
    with patch.object(fs.product_repo, "increase_stock_bulk", restock):
        done = await fs.finalize_ended_sales(factory, _Redis(), 30)
    assert done == 0
    restock.assert_not_awaited()
    upd_db.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_finalize_stops_when_redis_down():
    from redis.exceptions import ConnectionError
    select_db = AsyncMock()
    select_db.execute.return_value = _Result(scalars=[1, 2])
    redis = _Redis()
    redis.get = AsyncMock(side_effect=ConnectionError("down"))

    @asynccontextmanager
    async def factory():
        yield select_db
    assert await fs.finalize_ended_sales(factory, redis, 30) == 0
    assert redis.get.await_count == 1


# ---- 登記關注與開賣前預熱 ---------------------------------------------------------

PREWARM = SimpleNamespace(FLASH_PREWARM_LEAD_SECONDS=120, FLASH_PREWARM_HOLD_SECONDS=300,
                          FLASH_PREWARM_MAX_USERS=100_000)


def _sale(starts_in: float, lasts: float = 3600, sale_id: int = 5):
    return SimpleNamespace(id=sale_id, starts_at=NOW + timedelta(seconds=starts_in),
                           ends_at=NOW + timedelta(seconds=starts_in + lasts))


def _buyer(uid: int = 1):
    from app.schemas.user import AuthUser as User
    return User(id=uid, email=f"u{uid}@example.com", username=f"u{uid}", role="buyer",
                is_active=True, is_verified=False, token_version=0)


@pytest.mark.parametrize("starts_in,lasts,expected", [
    (121, 3600, None),       # 還沒進入預熱時段
    (120, 3600, 420),        # 剛進入：保留到開賣後 HOLD 秒
    (30, 3600, 330),
    (0, 3600, 300),
    (-100, 3600, 200),       # 已開賣：保留到開賣後 HOLD 秒為止
    (-300, 3600, None),      # 已超過 HOLD：不再預熱
    (-50, 40, None),         # 已結束
])
def test_prewarm_ttl_window(starts_in, lasts, expected):
    assert fs._prewarm_ttl(_sale(starts_in, lasts), NOW, PREWARM) == expected


class _SubRedis(_Redis):
    def __init__(self, fail=False):
        super().__init__()
        self.fail = fail

    def pipeline(self, transaction=True):
        pipe = _Pipe(self.calls)
        if self.fail:
            async def boom():
                from redis.exceptions import ConnectionError as RCE
                raise RCE("down")
            pipe.execute = boom
        return pipe


@pytest.mark.asyncio
async def test_subscribe_before_window_only_records():
    redis, cache = _SubRedis(), AsyncMock()
    with patch.object(fs, "redis_client", redis), patch.object(fs, "cache_users", cache), \
         patch.object(fs, "get_settings", return_value=PREWARM), \
         patch.object(fs.FlashSaleService, "_get_sale", AsyncMock(return_value=_sale(3600, 600))):
        r = await fs.flash_sale_service.subscribe(MagicMock(), 5, _buyer(7))
    assert r.subscribed and r.flash_sale_id == 5
    assert redis.calls[0] == ("sadd", ("fs:5:subs", 7), {})
    name, (k, ttl), _ = redis.calls[1]
    assert (name, k) == ("expire", "fs:5:subs") and 4199 <= ttl <= 4200 + 86400
    cache.assert_not_awaited()


@pytest.mark.asyncio
async def test_subscribe_inside_window_warms_self_and_tolerates_cache_failure():
    from redis.exceptions import ConnectionError as RCE
    cache = AsyncMock(side_effect=RCE("cache down"))
    with patch.object(fs, "redis_client", _SubRedis()), patch.object(fs, "cache_users", cache), \
         patch.object(fs, "get_settings", return_value=PREWARM), \
         patch.object(fs.FlashSaleService, "_get_sale", AsyncMock(return_value=_sale(30))):
        r = await fs.flash_sale_service.subscribe(MagicMock(), 5, _buyer(7))
    assert r.subscribed                       # 快取寫入失敗不影響登記
    (users, ttl), _ = cache.call_args
    assert [u.id for u in users] == [7] and 300 < ttl <= 330


@pytest.mark.asyncio
async def test_subscribe_ended_is_410_and_redis_down_is_503():
    with patch.object(fs, "redis_client", _SubRedis()), \
         patch.object(fs.FlashSaleService, "_get_sale", AsyncMock(return_value=_sale(-100, 50))):
        with pytest.raises(HTTPException) as e:
            await fs.flash_sale_service.subscribe(MagicMock(), 5, _buyer())
    assert e.value.status_code == 410
    with patch.object(fs, "redis_client", _SubRedis(fail=True)), \
         patch.object(fs.FlashSaleService, "_get_sale", AsyncMock(return_value=_sale(600))):
        with pytest.raises(HTTPException) as e:
            await fs.flash_sale_service.subscribe(MagicMock(), 5, _buyer())
    assert e.value.status_code == 503


class _WarmRedis:
    def __init__(self, members, warmed=()):
        self.members, self.warmed, self.sets = members, set(warmed), []

    async def exists(self, k):
        return int(k in self.warmed)

    async def sscan_iter(self, k, count=None):
        for m in self.members.get(k, []):
            yield str(m)

    async def set(self, k, v, ex=None):
        self.sets.append((k, v, ex))


def _warm_db(sales, user_batches):
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[_Result(scalars=sales)] + [_Result(scalars=b) for b in user_batches])
    return db


@pytest.mark.asyncio
async def test_prewarm_loads_subscribers_in_chunks_and_marks_sale():
    sale = _sale(60)
    ids = list(range(1, 2501))
    redis = _WarmRedis({"fs:5:subs": ids})
    batches = [[_buyer(i) for i in ids[:1000]], [_buyer(i) for i in ids[1000:2000]], [_buyer(i) for i in ids[2000:2400]]]
    db = _warm_db([sale], batches)
    cache = AsyncMock(side_effect=lambda users, ttl: len(list(users)))
    with patch.object(fs, "cache_users", cache), patch.object(fs, "get_settings", return_value=PREWARM):
        assert await fs.prewarm_flash_sales(_factory(db), redis, NOW) == 2400   # 100 人停用：不寫入
    sale_sql = _sql(db.execute.await_args_list[0].args[0])
    assert "finalized_at IS NULL" in sale_sql and "starts_at <=" in sale_sql and "ends_at >" in sale_sql
    user_sql = _sql(db.execute.await_args_list[1].args[0])
    assert "users.id IN" in user_sql and "users.is_active IS true" in user_sql
    assert [len(c.args[0]) for c in cache.await_args_list] == [1000, 1000, 400]
    assert {c.args[1] for c in cache.await_args_list} == {360}
    assert redis.sets == [("fs:5:warmed", 2400, 360)]


@pytest.mark.asyncio
async def test_prewarm_skips_already_warmed_and_caps_users():
    a, b = _sale(60, sale_id=5), _sale(90, sale_id=6)
    redis = _WarmRedis({"fs:5:subs": [1, 2], "fs:6:subs": list(range(1, 11))}, warmed={"fs:5:warmed"})
    db = _warm_db([a, b], [[_buyer(i) for i in range(1, 4)]])
    cache = AsyncMock(side_effect=lambda users, ttl: len(list(users)))
    settings = SimpleNamespace(**{**vars(PREWARM), "FLASH_PREWARM_MAX_USERS": 3})
    with patch.object(fs, "cache_users", cache), patch.object(fs, "get_settings", return_value=settings):
        assert await fs.prewarm_flash_sales(_factory(db), redis, NOW) == 3
    assert len(cache.await_args_list) == 1
    assert redis.sets == [("fs:6:warmed", 3, 390)]


@pytest.mark.asyncio
async def test_prewarm_failure_leaves_sale_unmarked_for_retry():
    from redis.exceptions import ConnectionError as RCE
    redis = _WarmRedis({"fs:5:subs": [1]})
    db = _warm_db([_sale(60)], [[_buyer(1)]])
    with patch.object(fs, "cache_users", AsyncMock(side_effect=RCE("cache down"))), \
         patch.object(fs, "get_settings", return_value=PREWARM):
        with pytest.raises(RCE):
            await fs.prewarm_flash_sales(_factory(db), redis, NOW)
    assert redis.sets == []


@pytest.mark.asyncio
async def test_expirer_prewarm_errors_do_not_fail_the_sweep():
    from app.jobs import expire_orders
    with patch.object(expire_orders, "prewarm_flash_sales", AsyncMock(side_effect=RuntimeError("boom"))):
        assert await expire_orders.prewarm() == 0
    with patch.object(expire_orders, "prewarm_flash_sales", AsyncMock(return_value=42)):
        assert await expire_orders.prewarm() == 42


@pytest.mark.asyncio
async def test_cache_users_uses_same_format_as_auth_cache():
    from app.dependencies import auth
    calls = []
    with patch.object(auth, "redis_cache_client", _Redis()) as r:
        r.calls = calls
        assert await auth.cache_users([_buyer(3), _buyer(4)], 120) == 2
        assert await auth.cache_users([], 120) == 0
    assert [(n, a[0], kw) for n, a, kw in calls] == [("set", "user:3", {"ex": 120}), ("set", "user:4", {"ex": 120})]
    from app.schemas.user import AuthUser as User
    assert User.model_validate_json(calls[0][1][1]).id == 3


# ---- metrics -----------------------------------------------------------------

def test_metric_outcomes_are_precreated():
    """所有 outcome 啟動時就以 0 存在：第一波搶購不會因為 Prometheus 沒有前一個樣本而在 increase() 中消失。"""
    import inspect
    import re
    from prometheus_client import REGISTRY
    from app.observability import metrics
    used = {o for o, _, _ in fs._PURCHASE_ERRORS.values()} | set(
        re.findall(r'FLASH_PURCHASES\.labels\("(\w+)"\)', inspect.getsource(fs)))
    assert used <= set(metrics.FLASH_PURCHASE_OUTCOMES)
    assert {"confirmed", "duplicate", "failed"} == set(metrics.FLASH_ORDER_OUTCOMES)
    for o in metrics.FLASH_PURCHASE_OUTCOMES:
        assert REGISTRY.get_sample_value("flash_sale_purchases_total", {"outcome": o}) is not None
    for o in metrics.FLASH_ORDER_OUTCOMES:
        assert REGISTRY.get_sample_value("flash_sale_orders_total", {"outcome": o}) is not None
