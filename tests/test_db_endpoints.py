"""app/db_endpoints.py：多個 PgBouncer 之間的分擔、故障切換與恢復。"""
import asyncio
import time
from types import SimpleNamespace

import asyncpg
import pytest

from app.db_endpoints import EndpointSet, parse_hosts


class FakeConn:
    def __init__(self, host):
        self.host, self.closed, self.hang = host, False, False

    def is_closed(self):
        return self.closed

    def terminate(self):
        self.closed = True

    async def execute(self, sql):
        if self.no_backend:
            raise asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation")
        if self.hang:
            await asyncio.sleep(60)


class Net:
    """假的網路：down 的 host 拒絕連線，hang 的 host 沒有回應。"""
    def __init__(self):
        self.down, self.hang, self.calls, self.conns = set(), set(), [], []
        self.no_backend = set()     # 接受登入，但查詢時斷線

    async def connect(self, *args, host, port, timeout, **kw):
        self.calls.append(host)
        if host in self.down:
            raise asyncpg.CannotConnectNowError("starting up")
        if host in self.hang:
            await asyncio.wait_for(asyncio.sleep(60), timeout)
        conn = FakeConn(host)
        conn.no_backend = host in self.no_backend
        self.conns.append(conn)
        return conn


def make(net, hosts="a,b", **kw):
    return EndpointSet("t", parse_hosts(hosts, 6432),
                       **{**dict(interval=0.01, timeout=0.05, failures=2, connect=net.connect), **kw})


async def until(cond, timeout=3):
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.005)


URL = SimpleNamespace(username="u", password="p", database="d")


def test_parse_hosts():
    assert parse_hosts("a, b:6433,", 6432) == [("a", 6432), ("b", 6433)]
    assert parse_hosts("", 1) == []


@pytest.mark.asyncio
async def test_connections_are_spread_evenly():
    s = make(Net())
    conns = [await s.connect() for _ in range(6)]
    assert sorted(c.host for c in conns) == ["a"] * 3 + ["b"] * 3


@pytest.mark.asyncio
async def test_connect_falls_over_and_then_avoids_the_failed_path():
    net = Net(); net.down.add("a")
    s = make(net, interval=10)
    conns = [await s.connect() for _ in range(5)]
    assert {c.host for c in conns} == {"b"}
    assert net.calls.count("a") <= 1


@pytest.mark.asyncio
async def test_login_ok_but_backend_gone_uses_the_other_path():
    net = Net(); net.no_backend.add("a")
    s = make(net)
    assert {(await s.connect()).host for _ in range(4)} == {"b"}
    assert all(c.closed for c in net.conns if c.host == "a")


@pytest.mark.asyncio
async def test_connect_timeout_on_every_path_is_reported_as_unavailable(monkeypatch):
    from app.db_errors import is_db_unavailable
    monkeypatch.setattr("app.db_endpoints.CONNECT_TIMEOUT", 0.02)
    net = Net(); net.hang |= {"a", "b"}
    with pytest.raises(asyncpg.CannotConnectNowError) as e:
        await make(net).connect()
    assert is_db_unavailable(e.value)


@pytest.mark.asyncio
async def test_connect_raises_when_every_path_fails():
    net = Net(); net.down |= {"a", "b"}
    with pytest.raises(asyncpg.CannotConnectNowError):
        await make(net).connect()
    assert sorted(net.calls) == ["a", "b"]


@pytest.mark.asyncio
async def test_non_availability_error_is_not_retried_elsewhere():
    calls = []

    async def connect(**kw):
        calls.append(kw["host"])
        raise asyncpg.InvalidPasswordError("bad password")
    s = EndpointSet("t", parse_hosts("a,b", 1), interval=1, timeout=1, failures=2, connect=connect)
    with pytest.raises(asyncpg.InvalidPasswordError):
        await s.connect()
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_hung_path_is_detected_dropped_and_recovers():
    net = Net(); s = make(net)
    a, b = s.endpoints
    pool = [await s.connect() for _ in range(4)]
    s.start(URL)
    try:
        await until(lambda: a.last_success and b.last_success)
        net.hang.add("a")
        for c in net.conns:
            c.hang = c.host == "a"
        await until(lambda: not a.up)
        assert b.up
        assert all(c.closed == (c.host == "a") for c in pool)      # 卡住的連線被中斷，正常的不受影響
        assert (await s.connect()).host == "b"
        net.hang.clear()
        await until(lambda: a.up)
        assert (await s.connect()).host == "a"
    finally:
        await s.stop()


@pytest.mark.asyncio
async def test_database_outage_does_not_mark_paths_failed():
    """兩條路徑同時失敗 = 資料庫本身的問題（主庫切換），不中斷連線；恢復時先後不一也不誤判。"""
    net = Net(); s = make(net, failures=2)
    a, b = s.endpoints
    conn = await s.connect()
    err = asyncpg.CannotConnectNowError("x")
    for e in (a, b):
        s.record(e, None)
    for _ in range(20):
        s.record(a, err); s.record(b, err)
    assert a.up and b.up and not conn.closed
    s.record(b, None)           # b 先恢復
    s.record(a, err)            # a 晚一次探測才恢復
    assert a.up
    s.record(a, None)
    assert a.up and b.up


@pytest.mark.asyncio
async def test_rebalance_moves_connections_back_gradually():
    net = Net(); s = make(net, interval=0)
    net.down.add("a")
    conns = [await s.connect() for _ in range(6)]
    net.down.clear()
    await asyncio.sleep(0.01)
    assert s._should_move(conns[0]) is True
    assert s._should_move(conns[1]) is False     # 每 REBALANCE_INTERVAL 最多一條
    conns[0].terminate(); conns[1].terminate()
    fresh = [await s.connect(), await s.connect()]
    assert {c.host for c in fresh} == {"a"}
    s._next_rebalance = 0
    assert s._should_move(fresh[0]) is False     # 只從較多的那一邊移出


@pytest.mark.asyncio
async def test_disconnect_triggers_an_immediate_probe():
    """HAProxy 停止時不等下一輪探測（這裡設 60 秒）。"""
    net = Net(); s = make(net, interval=60)
    a, b = s.endpoints
    s.start(URL)
    try:
        await until(lambda: a.last_success and b.last_success)
        net.down.add("a")
        for c in net.conns:
            c.closed = c.host == "a"
        for wake in s._wake.values():
            wake.set()
        await until(lambda: not a.up, timeout=1)
        assert b.up
    finally:
        await s.stop()


@pytest.mark.asyncio
async def test_single_host_does_nothing():
    net = Net(); s = make(net, hosts="a")
    s.start(URL)
    assert not s._tasks
    await s.stop()


def test_multi_host_url_is_valid():
    from sqlalchemy.engine import make_url
    from app.config import Settings
    s = Settings(DATABASE_WRITE_HOST="a,b", DATABASE_WRITE_PORT=6432, DATABASE_WRITE_PASSWORD="p", DATABASE_WRITE_URI=None,
                 DATABASE_READ_HOST="a:6433,b", DATABASE_READ_PASSWORD="p", JWT_SECRET_KEY="x", SECRET_KEY="x")
    assert make_url(s.DATABASE_WRITE_URI).host == "a"


def test_broken_connection_state_is_db_unavailable():
    from app.db_errors import is_db_unavailable
    assert is_db_unavailable(asyncpg.InternalClientError("cannot switch to state 15; another operation (2) is in progress"))
    assert is_db_unavailable(asyncpg.IdleInTransactionSessionTimeoutError("x"))
    assert not is_db_unavailable(asyncpg.InternalClientError("got result for unknown protocol state"))
