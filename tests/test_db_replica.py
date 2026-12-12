"""唯讀副本路由（app/db_replica.py）：健康判斷與故障時改查主庫。"""
import asyncio
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest
from sqlalchemy.exc import OperationalError, ProgrammingError

from app import db_replica
from app.db_replica import ReplicaMonitor, replica_read


def _monitor(**kw):
    kw.setdefault("max_lag", 5.0)
    return ReplicaMonitor(object(), interval=1.0, timeout=1.0, **kw)


def _probe_returning(*rows):
    it = iter(rows)

    async def probe():
        row = next(it)
        if isinstance(row, BaseException):
            raise row
        return row
    return probe


@pytest.mark.asyncio
async def test_monitor_health_rules():
    m = _monitor()
    assert not m.usable() and m.reason == "not checked yet"   # 第一次探測前走主庫
    # (in_recovery, wal receiver status, caught_up, 距最後重播交易秒數)
    m._probe = _probe_returning(
        (True, "streaming", True, 300.0),       # 都重播完：主庫閒置多久都算 0
        (True, None, True, 0.0),                # WAL receiver 沒在跑：receive_lsn 停住會看起來「已追上」
        (True, "waiting", True, 0.0),
        (False, None, None, None),              # 被 promote
        ConnectionRefusedError("down"),
        (True, "streaming", True, 0.2),
    )
    results = []
    for _ in range(6):
        await m.check_once()
        results.append((m.usable(), m.reason))
    assert [u for u, _ in results] == [True, False, False, False, False, True]
    assert "not running" in results[1][1] and "waiting" in results[2][1]
    assert "promoted" in results[3][1]
    assert results[4][1].startswith("probe failed: ConnectionRefusedError")
    assert m.lag == 0.0


@pytest.mark.asyncio
async def test_lag_estimate_is_min_of_two_upper_bounds():
    """
    a = 距最後重播交易的時間（主庫閒置後第一筆寫入會嚴重高估）
    b = 連續沒追上的時間 + 探測間隔（持續大量寫入時會高估）
    取 min：兩種誤判都避開，真的卡住時兩者都增加才判定落後。
    """
    m = _monitor(max_lag=5.0)
    clock = [1000.0]
    rows = []
    m._probe = lambda: _ret(rows.pop(0))
    with patch.object(db_replica.time, "monotonic", lambda: clock[0]):
        # 主庫閒置 70 秒後的第一筆寫入：a = 70，b = 1 → 1 秒，不誤判
        rows.append((True, "streaming", False, 70.0))
        await m.check_once()
        assert m.usable() and m.lag == pytest.approx(1.0)
        # 持續大量寫入：每次探測都「差一點點」，b 一路累積，但 a 很小
        for _ in range(30):
            clock[0] += 1
            rows.append((True, "streaming", False, 0.01))
            await m.check_once()
        assert m.usable() and m.lag == pytest.approx(0.01)
        # 追上：重設
        rows.append((True, "streaming", True, 0.0))
        await m.check_once()
        assert m.lag == 0.0 and m._behind_since is None
        # 重播卡住：a、b 都增加，b 超過 5 秒後判定落後
        for t in range(7):
            clock[0] += 1
            rows.append((True, "streaming", False, 80.0 + t))
            await m.check_once()
            assert m.usable() == (t + 1 <= 5), (t, m.lag)
        assert "lag 7.0s > 5s" in m.reason


async def _ret(v):
    return v


@pytest.mark.asyncio
async def test_monitor_probe_timeout_marks_unhealthy():
    m = _monitor()
    m.timeout = 0.01

    async def hang():
        await asyncio.sleep(10)
    m._probe = hang
    m.healthy = True
    await m.check_once()
    assert not m.usable() and "TimeoutError" in m.reason


def test_disabled_monitor_is_never_usable():
    m = ReplicaMonitor(None, max_lag=5, interval=1, timeout=1)
    m.healthy = True
    assert not m.enabled and not m.usable()
    m.start()          # 沒有副本：不啟動背景探測
    assert m._task is None


class _Session:
    def __init__(self, name, calls):
        self.name, self.calls = name, calls


def _sessionmaker(name, calls):
    @asynccontextmanager
    async def make():
        calls.append(f"open {name}")
        try:
            yield _Session(name, calls)
        finally:
            calls.append(f"close {name}")
    return make


@pytest.fixture
def sessions():
    calls = []
    with patch.object(db_replica, "ReplicaSessionLocal", _sessionmaker("replica", calls)), \
         patch.object(db_replica, "ReadSessionLocal", _sessionmaker("primary", calls)):
        yield calls


def _healthy_monitor():
    m = _monitor()
    m.healthy, m.lag = True, 0.0
    return m


@pytest.mark.asyncio
async def test_replica_read_uses_replica_when_healthy(sessions):
    async def fn(s):
        return s.name
    assert await replica_read(fn, monitor=_healthy_monitor()) == "replica"
    assert sessions == ["open replica", "close replica"]


@pytest.mark.asyncio
async def test_replica_read_skips_unhealthy_replica(sessions):
    m = _monitor()      # 尚未探測 = 不可用
    async def fn(s):
        return s.name
    assert await replica_read(fn, monitor=m) == "primary"
    assert sessions == ["open primary", "close primary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [
    OperationalError("SELECT", {}, Exception("canceling statement due to conflict with recovery")),
    ConnectionResetError("reset"),
    asyncio.TimeoutError(),
])
async def test_replica_failure_retries_on_primary_and_marks_unhealthy(sessions, exc):
    m = _healthy_monitor()

    async def fn(s):
        if s.name == "replica":
            raise exc
        return s.name
    assert await replica_read(fn, monitor=m) == "primary"
    assert sessions == ["open replica", "close replica", "open primary", "close primary"]
    assert not m.usable() and m.reason.startswith("query failed")
    # 之後的請求直接走主庫，直到下一次探測恢復
    sessions.clear()
    assert await replica_read(fn, monitor=m) == "primary"
    assert sessions == ["open primary", "close primary"]


@pytest.mark.asyncio
async def test_replica_read_does_not_swallow_programming_bugs(sessions):
    """非 DB / 連線錯誤（程式錯誤）不重試，直接往上拋。"""
    m = _healthy_monitor()

    async def fn(s):
        raise KeyError("bug")
    with pytest.raises(KeyError):
        await replica_read(fn, monitor=m)
    assert m.usable()


@pytest.mark.asyncio
async def test_replica_sql_error_also_fails_on_primary(sessions):
    """SQL 錯誤在副本與主庫都會發生：改查主庫後照樣拋出（不會被吞掉變成空結果）。"""
    m = _healthy_monitor()
    err = ProgrammingError("SELECT", {}, Exception("syntax error"))

    async def fn(s):
        raise err
    with pytest.raises(ProgrammingError):
        await replica_read(fn, monitor=m)
    assert sessions[-2:] == ["open primary", "close primary"]


def test_replica_url_defaults_to_read_credentials():
    from app import database
    from app.config import get_settings
    s = get_settings()
    with patch.object(s, "DATABASE_REPLICA_HOST", "pgbouncer"), \
         patch.object(s, "DATABASE_REPLICA_PORT", 6432), \
         patch.object(s, "DATABASE_REPLICA_NAME", "ecommerce_replica"):
        url = database._replica_url()
    assert (url.host, url.port, url.database) == ("pgbouncer", 6432, "ecommerce_replica")
    assert (url.username, url.password) == (s.DATABASE_READ_USER, s.DATABASE_READ_PASSWORD)
    with patch.object(s, "DATABASE_REPLICA_HOST", None):
        assert database._replica_url() is None
