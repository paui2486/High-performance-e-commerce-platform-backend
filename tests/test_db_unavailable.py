"""主庫切換 / 中斷：錯誤分類、503 回應、商品瀏覽改由副本回應。"""
import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import DBAPIError, IntegrityError

from app import db_replica
from app.db_errors import PrimaryDown, is_db_unavailable
from app.db_replica import ReplicaMonitor, replica_read
from app.observability.middleware import ObservabilityMiddleware


def wrapped(orig, cls=DBAPIError, invalidated=False):
    """SQLAlchemy asyncpg dialect 的包裝方式：orig.__cause__ 是 asyncpg 的例外。"""
    adapter = Exception(str(orig))
    adapter.__cause__ = orig
    return cls("SELECT 1", {}, adapter, connection_invalidated=invalidated)


GONE = asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation")


@pytest.mark.parametrize("exc", [
    GONE, wrapped(GONE), PrimaryDown("x"),
    wrapped(asyncpg.InterfaceError("connection is closed")),
    wrapped(asyncpg.ProtocolViolationError("query_wait_timeout")),
    wrapped(asyncpg.AdminShutdownError("terminating connection due to administrator command")),
    wrapped(asyncpg.CannotConnectNowError("the database system is starting up")),
    wrapped(asyncpg.ReadOnlySQLTransactionError("cannot execute INSERT in a read-only transaction")),
    wrapped(Exception("?"), invalidated=True),
])
def test_failover_errors_are_unavailable(exc):
    assert is_db_unavailable(exc)


@pytest.mark.parametrize("exc", [
    wrapped(asyncpg.UniqueViolationError("dup"), IntegrityError), wrapped(asyncpg.UndefinedColumnError("x")),
    wrapped(asyncpg.QueryCanceledError("timeout")), asyncpg.InterfaceError("cannot perform operation: another operation"),
    ValueError("bug"), FileNotFoundError("not a db problem"), asyncio.TimeoutError(),
])
def test_other_errors_are_not(exc):
    assert not is_db_unavailable(exc)


@pytest.mark.asyncio
async def test_refused_connection_is_unavailable():
    with pytest.raises(OSError) as e:
        await asyncpg.connect(host="127.0.0.1", port=1, user="x", database="x", timeout=2)
    assert is_db_unavailable(e.value)


def test_unavailable_database_is_503_with_retry_after_and_bugs_stay_500():
    app = FastAPI()
    app.add_middleware(ObservabilityMiddleware, access_log=False, slow_request_ms=500, debug=False)

    @app.get("/down")
    async def down():
        raise wrapped(GONE)

    @app.get("/bug")
    async def bug():
        raise ValueError("secret detail")

    client = TestClient(app, raise_server_exceptions=False)
    r = client.get("/down")
    assert r.status_code == 503 and r.headers["retry-after"] == "1" and "retry" in r.json()["detail"]
    r = client.get("/bug")
    assert r.status_code == 500 and "retry-after" not in r.headers and "secret" not in r.text


@pytest.fixture
def db():
    """primary / replica 可各自設為故障；calls 記錄實際連了哪一台。"""
    state = {"primary": None, "replica": None, "calls": []}

    def conn(name):
        @asynccontextmanager
        async def make():
            state["calls"].append(name)
            if state[name]:
                raise state[name]
            yield name
        return make
    with patch.object(db_replica, "read_connection", conn("primary")), \
         patch.object(db_replica, "replica_connection", conn("replica")), \
         patch.object(db_replica, "replica_engine", object()), patch.object(db_replica, "_primary_down_until", 0.0):
        yield state


def unhealthy_monitor():
    return ReplicaMonitor(object(), max_lag=5, interval=1, timeout=1)   # 副本與主庫斷線 → 判為不可用


async def which(conn):
    return conn


@pytest.mark.asyncio
async def test_list_is_served_by_the_replica_while_the_primary_is_down(db):
    db["primary"] = wrapped(GONE)
    assert await replica_read(which, monitor=unhealthy_monitor()) == "replica"
    assert await replica_read(which, monitor=unhealthy_monitor()) == "replica"
    assert db["calls"] == ["primary", "replica", "replica"]     # 第二次不再等主庫
    db["primary"] = None
    db_replica._primary_down_until = 0.0
    assert await replica_read(which, monitor=unhealthy_monitor()) == "primary"


@pytest.mark.asyncio
async def test_original_error_when_the_replica_is_down_too(db):
    db["primary"], db["replica"] = wrapped(GONE), wrapped(asyncpg.CannotConnectNowError("x"))
    with pytest.raises(DBAPIError) as e:
        await replica_read(which, monitor=unhealthy_monitor())
    assert e.value is db["primary"]


@pytest.mark.asyncio
async def test_sql_errors_do_not_fall_back(db):
    db["primary"] = wrapped(asyncpg.UndefinedColumnError("bug"))
    with pytest.raises(DBAPIError):
        await replica_read(which, monitor=unhealthy_monitor())
    assert db["calls"] == ["primary"]


@pytest.mark.asyncio
async def test_product_detail_from_the_replica_is_not_cached(db):
    """副本可能落後：寫回「靠主動失效」的詳情快取，舊價格會一直留到 TTL。"""
    from app.routers import products
    from app.services import product_cache
    db["primary"] = wrapped(GONE)
    cache = AsyncMock()
    cache.get.return_value = None
    with patch.object(product_cache, "redis_cache_client", cache), \
         patch.object(products.product_repo, "get_active_row", AsyncMock(return_value=("row",))), \
         patch.object(products, "product_json", lambda row: b"{}"):
        r = await products.get_product(1)
    assert r.body == b"{}" and r.headers["x-cache"] == "STALE"
    cache.set.assert_not_called()
