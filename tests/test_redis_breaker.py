"""Redis circuit breaker：狀態機、與 redis-py client 的整合、Redis 卡住時登入 / 認證的延遲。"""
import asyncio
import logging
import time

import pytest
import pytest_asyncio
from fastapi import HTTPException
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import NoScriptError, ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app import ratelimit
from app.dependencies import auth
from app.redis_breaker import (
    CLOSED, HALF_OPEN, OPEN, BreakerRedis, CircuitBreaker, CircuitOpenError, SuppressCircuitOpenLogs,
)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make(threshold=3, reset=5.0):
    clock = Clock()
    return CircuitBreaker("test", threshold, reset, clock=clock), clock


async def fail(exc=RedisTimeoutError("Timeout reading from socket")):
    raise exc


async def ok():
    return "OK"


async def trip(b, n):
    for _ in range(n):
        with pytest.raises(RedisTimeoutError):
            await b.call(fail)


# ---- 狀態機 ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_opens_after_consecutive_failures_and_fails_fast():
    b, _ = make(threshold=3)
    await trip(b, 2)
    assert b.state == CLOSED
    await trip(b, 1)
    assert b.state == OPEN
    called = False

    async def should_not_run():
        nonlocal called
        called = True

    with pytest.raises(CircuitOpenError):
        await b.call(should_not_run)
    assert not called
    # 既有的 except RedisError / ConnectionError 分支照常處理
    assert issubclass(CircuitOpenError, RedisConnectionError)


@pytest.mark.asyncio
async def test_success_resets_consecutive_count():
    b, _ = make(threshold=3)
    for _ in range(5):
        await trip(b, 2)
        assert await b.call(ok) == "OK"
    assert b.state == CLOSED and b.failures == 0


@pytest.mark.asyncio
async def test_response_errors_mean_redis_is_alive():
    """NOSCRIPT / NOPERM 等是 Redis 的回覆，不是故障：不計入失敗，也能讓探測成功。"""
    b, clock = make(threshold=2)
    for _ in range(5):
        with pytest.raises(NoScriptError):
            await b.call(fail, NoScriptError("NOSCRIPT"))
    assert b.state == CLOSED
    await trip(b, 2)
    clock.now += 5
    with pytest.raises(ResponseError):
        await b.call(fail, ResponseError("NOPERM"))
    assert b.state == CLOSED


@pytest.mark.asyncio
async def test_half_open_allows_single_probe_then_closes():
    b, clock = make(threshold=1, reset=5)
    await trip(b, 1)
    clock.now += 4.9
    with pytest.raises(CircuitOpenError):
        await b.call(ok)
    clock.now += 0.1
    gate = asyncio.Event()

    async def slow_probe():
        await gate.wait()
        return "PONG"

    probe = asyncio.create_task(b.call(slow_probe))
    await asyncio.sleep(0)
    assert b.state == HALF_OPEN
    with pytest.raises(CircuitOpenError):      # 探測進行中，其他請求仍直接失敗
        await b.call(ok)
    gate.set()
    assert await probe == "PONG"
    assert b.state == CLOSED
    assert await b.call(ok) == "OK"


@pytest.mark.asyncio
async def test_failed_probe_reopens_for_another_period():
    b, clock = make(threshold=1, reset=5)
    await trip(b, 1)
    clock.now += 5
    await trip(b, 1)                            # 探測失敗
    assert b.state == OPEN and b.opened_at == clock.now
    clock.now += 4
    with pytest.raises(CircuitOpenError):
        await b.call(ok)
    clock.now += 1
    assert await b.call(ok) == "OK" and b.state == CLOSED


@pytest.mark.asyncio
async def test_cancelled_probe_lets_next_request_probe():
    b, clock = make(threshold=1, reset=5)
    await trip(b, 1)
    clock.now += 5

    async def hang():
        await asyncio.sleep(10)

    task = asyncio.create_task(b.call(hang))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await b.call(ok) == "OK" and b.state == CLOSED


@pytest.mark.asyncio
async def test_stragglers_do_not_flip_open_breaker():
    """開啟前就送出、開啟後才回來的請求：成功不關閉、失敗不延長。"""
    b, clock = make(threshold=1, reset=5)
    gate = asyncio.Event()

    async def late_ok():
        await gate.wait()
        return "OK"

    straggler = asyncio.create_task(b.call(late_ok))
    await asyncio.sleep(0)
    await trip(b, 1)
    opened_at = b.opened_at
    gate.set()
    await straggler
    assert b.state == OPEN and b.opened_at == opened_at


# ---- 與 redis-py 整合：Redis「卡住」（接受連線但不回應） -------------------

@pytest_asyncio.fixture
async def hanging_redis():
    tasks = set()

    async def handler(reader, writer):
        tasks.add(asyncio.current_task())
        try:
            await reader.read(1 << 16)
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    yield port
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    server.close()
    await server.wait_closed()


@pytest.mark.asyncio
async def test_client_commands_pipelines_and_scripts_go_through_breaker(hanging_redis):
    breaker = CircuitBreaker("it", failure_threshold=3, reset_timeout=60)
    client = BreakerRedis(breaker=breaker, host="127.0.0.1", port=hanging_redis,
                          socket_timeout=0.05, socket_connect_timeout=0.05)
    script = client.register_script("return 1")
    calls = [lambda: client.get("k"),
             lambda: client.pipeline(transaction=False).get("k").ttl("k").execute(),
             lambda: script(keys=["k"])]
    for call in calls:                          # 3 種呼叫各逾時一次 → 開啟
        with pytest.raises(RedisTimeoutError):
            await call()
    assert breaker.state == OPEN
    for call in calls:
        start = time.perf_counter()
        with pytest.raises(CircuitOpenError):
            await call()
        assert time.perf_counter() - start < 0.01
    await client.aclose()


@pytest.mark.asyncio
async def test_login_and_auth_latency_when_redis_hangs(hanging_redis, monkeypatch):
    """
    修正前：Redis 卡住時登入多等 3 × socket_timeout，每個已登入請求等 1 × socket_timeout 才 503。
    breaker 開啟後：登入的 Redis 檢查 fail-open、黑名單 fail-closed，都不再等待。
    """
    breaker = CircuitBreaker("state", failure_threshold=5, reset_timeout=60)
    client = BreakerRedis(breaker=breaker, host="127.0.0.1", port=hanging_redis,
                          socket_timeout=0.1, socket_connect_timeout=0.1)
    monkeypatch.setattr(ratelimit, "redis_client", client)
    monkeypatch.setattr(ratelimit, "_gcra", client.register_script(ratelimit._GCRA_LUA))
    monkeypatch.setattr(auth, "redis_client", client)

    async def login_redis_calls():
        await ratelimit.hit(ratelimit.LOGIN_PER_IP, "1.2.3.4")
        await ratelimit.check_login_allowed("someone")
        await ratelimit.clear_login_failures("someone")

    start = time.perf_counter()
    await login_redis_calls()                   # breaker 尚未開啟：3 次逾時
    first = time.perf_counter() - start
    await login_redis_calls()                   # 第 5 次失敗時開啟
    assert breaker.state == OPEN

    start = time.perf_counter()
    for _ in range(100):
        await login_redis_calls()
    per_login = (time.perf_counter() - start) / 100
    start = time.perf_counter()
    with pytest.raises(HTTPException) as e:
        await auth.is_token_revoked({"jti": "x"}, "t")
    assert e.value.status_code == 503           # 黑名單仍然 fail-closed
    blacklist = time.perf_counter() - start

    assert first >= 0.3
    assert per_login < 0.005 and blacklist < 0.005
    await client.aclose()


# ---- log ------------------------------------------------------------------

def test_circuit_open_warnings_are_suppressed_but_real_errors_are_not():
    f = SuppressCircuitOpenLogs()

    def rec(*args, exc=None):
        return logging.LogRecord("x", logging.WARNING, __file__, 1, "Redis failed: %s", args,
                                 (type(exc), exc, None) if exc else None)

    assert not f.filter(rec(CircuitOpenError("open")))
    assert not f.filter(rec(exc=CircuitOpenError("open")))
    assert f.filter(rec(RedisTimeoutError("timeout")))
    assert f.filter(rec("plain"))
