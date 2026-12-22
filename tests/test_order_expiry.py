"""未付款訂單逾時取消：SQL 形狀、job 迴圈、付款期限條件、payment_deadline。"""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.dialects import postgresql

from app.jobs import expire_orders
from app.models.order import Order, OrderStatus, PaymentStatus
from app.repositories.order import order_repo


def _sql(stmt) -> str:
    return str(stmt.compile(dialect=postgresql.dialect())).replace("\n", " ")


class _Result:
    def __init__(self, scalars=None, rows=None, scalar=None):
        self._scalars, self._rows, self._scalar = scalars or [], rows or [], scalar

    def scalars(self):
        return MagicMock(all=lambda: self._scalars)

    def all(self):
        return self._rows

    def scalar_one_or_none(self):
        return self._scalar

    def scalar_one(self):
        return self._scalar


@pytest.mark.asyncio
async def test_expire_batch_sql_shape():
    db = AsyncMock()
    db.info = {}  # AsyncSession.info：記錄待失效的商品快取
    db.execute.side_effect = [
        _Result(scalars=[11, 12]),                 # UPDATE orders ... RETURNING id
        _Result(rows=[(3, 2), (7, 5)]),            # SUM(quantity) GROUP BY product_id
        _Result(),                                 # lock products
        _Result(),                                 # restock: one UPDATE … FROM unnest
    ]
    db.connection = AsyncMock(return_value=db)  # Core 敘述在 session 的連線上執行：同一個 mock 記錄
    ids = await order_repo.expire_overdue_batch(db, timedelta(minutes=30), 200)
    assert ids == [11, 12]

    stmts = [_sql(c.args[0]) for c in db.execute.await_args_list]
    claim = stmts[0]
    assert claim.startswith("UPDATE orders SET status=")
    assert "FOR UPDATE SKIP LOCKED" in claim
    assert "orders.created_at < now() -" in claim
    assert "ORDER BY orders.created_at" in claim and "LIMIT" in claim
    assert "RETURNING orders.id" in claim
    # UPDATE 本身仍檢查 status，付款先成功的訂單不會被改成取消
    assert claim.count("orders.status =") == 2

    assert "GROUP BY order_items.product_id ORDER BY order_items.product_id" in stmts[1]
    assert "ORDER BY products.id FOR UPDATE" in stmts[2]
    assert "stock_quantity=(products.stock_quantity + v.qty)" in stmts[3] and "unnest(" in stmts[3]
    assert len(stmts) == 4   # 原本每個商品一條 UPDATE
    assert db.execute.await_args_list[3].args[1] == {"ids": [3, 7], "qtys": [2, 5]}


@pytest.mark.asyncio
async def test_expire_batch_nothing_overdue_skips_restock():
    db = AsyncMock()
    db.info = {}  # AsyncSession.info：記錄待失效的商品快取
    db.execute.side_effect = [_Result(scalars=[])]
    assert await order_repo.expire_overdue_batch(db, timedelta(minutes=30), 200) == []
    assert db.execute.await_count == 1


@pytest.mark.asyncio
async def test_cas_with_payment_deadline_uses_db_clock():
    db = AsyncMock()
    db.info = {}  # AsyncSession.info：記錄待失效的商品快取
    db.execute.return_value = _Result(scalar=1)
    assert await order_repo.compare_and_set_status(
        db, 5, OrderStatus.PENDING, OrderStatus.PAID, PaymentStatus.COMPLETED,
        created_within=timedelta(minutes=30))
    sql = _sql(db.execute.await_args.args[0])
    assert "orders.created_at > now() -" in sql


@pytest.mark.asyncio
async def test_cas_without_deadline_has_no_time_condition():
    db = AsyncMock()
    db.info = {}  # AsyncSession.info：記錄待失效的商品快取
    db.execute.return_value = _Result(scalar=None)
    assert not await order_repo.compare_and_set_status(db, 5, OrderStatus.PAID, OrderStatus.PROCESSING)
    assert "created_at" not in _sql(db.execute.await_args.args[0])


class _Session:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
async def test_run_once_loops_until_partial_batch():
    db = AsyncMock()
    db.info = {}  # AsyncSession.info：記錄待失效的商品快取
    batches = [[1, 2, 3], [4, 5, 6], [7]]
    before = expire_orders.ORDERS_EXPIRED._value.get()
    with patch.object(order_repo, "expire_overdue_batch", AsyncMock(side_effect=batches)) as exp, \
         patch.object(order_repo, "count_overdue", AsyncMock(return_value=0)):
        total = await expire_orders.run_once(lambda: _Session(db), timedelta(minutes=30), batch_size=3)
    assert total == 7
    assert exp.await_count == 3
    assert db.commit.await_count == 3            # 每批一筆交易
    assert expire_orders.ORDERS_EXPIRED._value.get() - before == 7
    assert expire_orders.PENDING_OVERDUE._value.get() == 0


@pytest.mark.asyncio
async def test_run_once_rolls_back_and_raises_on_error():
    db = AsyncMock()
    db.info = {}  # AsyncSession.info：記錄待失效的商品快取
    with patch.object(order_repo, "expire_overdue_batch", AsyncMock(side_effect=RuntimeError("db down"))):
        with pytest.raises(RuntimeError):
            await expire_orders.run_once(lambda: _Session(db), timedelta(minutes=30), batch_size=3)
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()


def test_payment_deadline_property():
    created = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    order = Order(status=OrderStatus.PENDING, created_at=created)
    assert order.payment_deadline == created + timedelta(minutes=30)
    order.status = OrderStatus.PAID
    assert order.payment_deadline is None


def test_pending_partial_index_declared():
    idx = {i.name: i for i in Order.__table__.indexes}["ix_orders_pending_created_at"]
    assert [c.name for c in idx.columns] == ["created_at"]
    assert "status = 'PENDING'" in str(idx.dialect_options["postgresql"]["where"])



@pytest.mark.asyncio
async def test_main_survives_failed_and_hung_sweeps(monkeypatch):
    """一輪拋例外、一輪卡住（被 sweep timeout 中斷）後，下一輪仍會執行並記錄成功。"""
    import asyncio
    settings = expire_orders.get_settings()
    monkeypatch.setattr(settings, "ORDER_EXPIRY_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(settings, "ORDER_EXPIRY_SWEEP_TIMEOUT_SECONDS", 0.05)
    calls = []

    async def fake_run_once():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db down")
        if len(calls) == 2:
            await asyncio.sleep(10)
        return 0

    runs = lambda r: expire_orders.EXPIRY_RUNS.labels(r)._value.get()
    err0, ok0 = runs("error"), runs("success")
    monkeypatch.setattr(expire_orders, "run_once", fake_run_once)
    monkeypatch.setattr(expire_orders, "settle_flash_sales", AsyncMock(return_value=0))
    monkeypatch.setattr(expire_orders, "setup_logging", lambda *a: None)
    monkeypatch.setattr(expire_orders, "start_http_server", lambda *a: None)
    monkeypatch.setattr(expire_orders, "engine", MagicMock(dispose=AsyncMock()))

    task = asyncio.create_task(expire_orders.main(once=False))
    for _ in range(300):
        await asyncio.sleep(0.01)
        if runs("success") > ok0:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert runs("error") - err0 == 2
    assert runs("success") - ok0 >= 1
