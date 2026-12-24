from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from redis.exceptions import ConnectionError as RedisConnectionError

from app import ratelimit
from app.observability.metrics import RATE_LIMITED, REDIS_ERRORS

RULE = ratelimit.RateLimit("test_rule", limit=10, period=60, burst=5)


def req(ip):
    return SimpleNamespace(client=SimpleNamespace(host=ip))


def counter(metric, *labels):
    return metric.labels(*labels)._value.get()


@pytest.fixture
def settings():
    s = SimpleNamespace(RATE_LIMIT_ENABLED=True, RATE_LIMIT_EXEMPT_CIDRS="")
    ratelimit._exempt_networks.cache_clear()
    with patch.object(ratelimit, "get_settings", return_value=s):
        yield s
    ratelimit._exempt_networks.cache_clear()


def ip_dependency(rule=RULE):
    return ratelimit.limit_per_ip(rule).dependency


def test_rule_interval():
    assert RULE.interval_ms == 6000
    assert ratelimit.REGISTER_PER_IP.interval_ms == 360_000


@pytest.mark.asyncio
async def test_allowed_request_passes_key_and_gcra_args(settings):
    gcra = AsyncMock(return_value=[1, 0])
    with patch.object(ratelimit, "_gcra", gcra):
        await ip_dependency()(req("1.2.3.4"))
    kwargs = gcra.call_args.kwargs
    assert kwargs["keys"] == ["rl:test_rule:1.2.3.4"]
    assert kwargs["args"] == [6000, 30000]  # interval, tolerance = interval × burst


@pytest.mark.asyncio
async def test_rejected_request_returns_429_with_retry_after(settings):
    before = counter(RATE_LIMITED, "test_rule")
    with patch.object(ratelimit, "_gcra", AsyncMock(return_value=[0, 2500])):
        with pytest.raises(HTTPException) as exc:
            await ip_dependency()(req("1.2.3.4"))
    assert exc.value.status_code == 429
    assert exc.value.headers["Retry-After"] == "3"  # 2.5 s 無條件進位
    assert counter(RATE_LIMITED, "test_rule") == before + 1


@pytest.mark.asyncio
async def test_retry_after_is_at_least_one_second(settings):
    with patch.object(ratelimit, "_gcra", AsyncMock(return_value=[0, 10])):
        with pytest.raises(HTTPException) as exc:
            await ip_dependency()(req("1.2.3.4"))
    assert exc.value.headers["Retry-After"] == "1"


@pytest.mark.asyncio
async def test_redis_failure_fails_open(settings):
    before = counter(REDIS_ERRORS, "rate_limit")
    with patch.object(ratelimit, "_gcra", AsyncMock(side_effect=RedisConnectionError("down"))):
        await ip_dependency()(req("1.2.3.4"))  # 不拋例外
    assert counter(REDIS_ERRORS, "rate_limit") == before + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("ip,exempt", [("10.1.2.3", True), ("192.168.0.9", True), ("8.8.8.8", False), ("not-an-ip", False)])
async def test_exempt_cidrs(settings, ip, exempt):
    settings.RATE_LIMIT_EXEMPT_CIDRS = "10.0.0.0/8, 192.168.0.0/24"
    gcra = AsyncMock(return_value=[1, 0])
    with patch.object(ratelimit, "_gcra", gcra):
        await ip_dependency()(req(ip))
    assert gcra.called is (not exempt)


@pytest.mark.asyncio
async def test_disabled_skips_redis(settings):
    settings.RATE_LIMIT_ENABLED = False
    gcra = AsyncMock()
    with patch.object(ratelimit, "_gcra", gcra):
        await ip_dependency()(req("1.2.3.4"))
    gcra.assert_not_called()


@pytest.mark.asyncio
async def test_per_user_limit_keys_on_user_id(settings):
    gcra = AsyncMock(return_value=[1, 0])
    dep = ratelimit.limit_per_user(RULE).dependency
    with patch.object(ratelimit, "_gcra", gcra):
        await dep(req("8.8.8.8"), current_user=SimpleNamespace(id=42))
    assert gcra.call_args.kwargs["keys"] == ["rl:test_rule:42"]


@pytest.mark.asyncio
async def test_per_user_limit_honours_exempt_source(settings):
    settings.RATE_LIMIT_EXEMPT_CIDRS = "172.16.0.0/12"
    gcra = AsyncMock(return_value=[0, 1000])
    dep = ratelimit.limit_per_user(RULE).dependency
    with patch.object(ratelimit, "_gcra", gcra):
        await dep(req("172.18.0.1"), current_user=SimpleNamespace(id=42))
    gcra.assert_not_called()


# ---- 登入失敗計數 -------------------------------------------------------------

def pipeline_returning(results):
    pipe = MagicMock()
    pipe.execute = AsyncMock(return_value=results)
    return pipe


@pytest.mark.asyncio
async def test_login_failure_key_is_case_insensitive_and_hashed():
    k1 = ratelimit._login_failure_key("Alice ")
    k2 = ratelimit._login_failure_key("alice")
    assert k1 == k2 and "alice" not in k1


@pytest.mark.asyncio
async def test_login_allowed_below_threshold(settings):
    redis = MagicMock()
    redis.pipeline.return_value = pipeline_returning([str(ratelimit.LOGIN_MAX_FAILURES - 1), 300])
    with patch.object(ratelimit, "redis_client", redis):
        await ratelimit.check_login_allowed("alice")


@pytest.mark.asyncio
async def test_login_locked_at_threshold_uses_ttl_as_retry_after(settings):
    redis = MagicMock()
    redis.pipeline.return_value = pipeline_returning([str(ratelimit.LOGIN_MAX_FAILURES), 321])
    with patch.object(ratelimit, "redis_client", redis):
        with pytest.raises(HTTPException) as exc:
            await ratelimit.check_login_allowed("alice")
    assert exc.value.status_code == 429
    assert exc.value.headers["Retry-After"] == "321"


@pytest.mark.asyncio
async def test_login_check_fails_open_on_redis_error(settings):
    redis = MagicMock()
    pipe = MagicMock()
    pipe.execute = AsyncMock(side_effect=RedisConnectionError("down"))
    redis.pipeline.return_value = pipe
    with patch.object(ratelimit, "redis_client", redis):
        await ratelimit.check_login_allowed("alice")


@pytest.mark.asyncio
async def test_record_failure_sets_window_only_once(settings):
    redis = MagicMock()
    pipe = pipeline_returning([1, True])
    redis.pipeline.return_value = pipe
    with patch.object(ratelimit, "redis_client", redis):
        await ratelimit.record_login_failure("alice")
    key = ratelimit._login_failure_key("alice")
    pipe.incr.assert_called_once_with(key)
    pipe.expire.assert_called_once_with(key, ratelimit.LOGIN_FAILURE_WINDOW, nx=True)


@pytest.mark.asyncio
async def test_clear_failures_on_success(settings):
    redis = MagicMock()
    redis.delete = AsyncMock()
    with patch.object(ratelimit, "redis_client", redis):
        await ratelimit.clear_login_failures("alice")
    redis.delete.assert_awaited_once_with(ratelimit._login_failure_key("alice"))


def test_limited_routes_have_rate_limit_dependency():
    """防止日後重構時不小心拿掉限流。"""
    from app.main import app

    from fastapi.routing import iter_route_contexts
    expected = {
        ("POST", "/api/v1/auth/login"),
        ("POST", "/api/v1/auth/register"),
        ("POST", "/api/v1/auth/refresh"),
        ("POST", "/api/v1/orders/"),
        ("POST", "/api/v1/orders/{order_id}/pay"),
    }
    found = set()
    for route in iter_route_contexts(app.routes):
        for dep in getattr(route, "dependencies", []):
            if dep.dependency.__module__ == "app.ratelimit":
                for method in route.methods:
                    found.add((method, route.path))
    assert expected <= found
