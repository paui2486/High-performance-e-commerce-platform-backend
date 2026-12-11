import time
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from redis.exceptions import ConnectionError as RedisConnectionError

from app.dependencies import auth
from app.models.user import UserRole
from app.schemas.user import User
from app.utils.security import create_access_token, create_refresh_token, decode_token


def creds(token):
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def make_user(**kw):
    data = dict(id=1, email="a@example.com", username="a", role=UserRole.BUYER, is_active=True, is_verified=False)
    data.update(kw)
    return User(**data)


@pytest.fixture
def redis_mock():
    m = AsyncMock()
    m.exists.return_value = 0
    m.get.return_value = None
    # 測試中狀態 Redis 與快取 Redis 指向同一個 mock
    with patch.object(auth, "redis_client", m), patch.object(auth, "redis_cache_client", m):
        yield m


def test_access_token_has_unique_jti():
    p1, p2 = decode_token(create_access_token(1)), decode_token(create_access_token(1))
    assert p1["jti"] and p1["jti"] != p2["jti"]


@pytest.mark.asyncio
async def test_valid_token_returns_cached_user_without_db(redis_mock):
    redis_mock.get.return_value = make_user().model_dump_json()
    with patch.object(auth, "ReadSessionLocal") as session_factory:
        user = await auth.get_current_user(creds(create_access_token(1)))
    assert user.id == 1
    session_factory.assert_not_called()


@pytest.mark.asyncio
async def test_revoked_token_is_rejected(redis_mock):
    redis_mock.exists.return_value = 1
    with pytest.raises(HTTPException) as exc:
        await auth.get_current_user(creds(create_access_token(1)))
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_refresh_token_cannot_be_used_as_access_token(redis_mock):
    with pytest.raises(HTTPException) as exc:
        await auth.get_current_user(creds(create_refresh_token(1)))
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_blacklist_unavailable_fails_closed(redis_mock):
    redis_mock.exists.side_effect = RedisConnectionError("down")
    with pytest.raises(HTTPException) as exc:
        await auth.get_current_user(creds(create_access_token(1)))
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_inactive_user_is_rejected(redis_mock):
    redis_mock.get.return_value = make_user(is_active=False).model_dump_json()
    with pytest.raises(HTTPException) as exc:
        await auth.get_current_user(creds(create_access_token(1)))
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_user_cache_read_failure_falls_back_to_db(redis_mock):
    redis_mock.get.side_effect = RedisConnectionError("down")
    with patch.object(auth, "ReadSessionLocal"), \
         patch.object(auth.user_repo, "get", new_callable=AsyncMock, return_value=make_user()):
        user = await auth.load_user(1)
    assert user.id == 1


@pytest.mark.asyncio
async def test_revoke_token_ttl_matches_remaining_lifetime(redis_mock):
    token = create_access_token(1)
    payload = decode_token(token)
    await auth.revoke_token(payload, token)
    key, value = redis_mock.set.call_args.args
    ttl = redis_mock.set.call_args.kwargs["ex"]
    assert key == f"bl:{payload['jti']}"
    assert 0 < ttl <= payload["exp"] - time.time() + 1


@pytest.mark.asyncio
async def test_require_seller(redis_mock):
    with pytest.raises(HTTPException) as exc:
        await auth.require_seller(current_user=make_user(role=UserRole.BUYER))
    assert exc.value.status_code == 403
    assert (await auth.require_seller(current_user=make_user(role=UserRole.SELLER))).role == UserRole.SELLER


@pytest.mark.asyncio
async def test_revoke_failure_raises_503_instead_of_pretending_success():
    """狀態 Redis 拒絕寫入（例如 noeviction 下記憶體已滿）時，登出 / refresh 不能回 200。"""
    from redis.exceptions import ResponseError

    state = AsyncMock()
    state.set.side_effect = ResponseError("OOM command not allowed when used memory > 'maxmemory'.")
    token = create_access_token(1)
    with patch.object(auth, "redis_client", state):
        with pytest.raises(HTTPException) as exc:
            await auth.revoke_token(decode_token(token), token)
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_blacklist_uses_state_redis_and_user_cache_uses_cache_redis():
    state, cache = AsyncMock(), AsyncMock()
    state.exists.return_value = 0
    cache.get.return_value = make_user(id=7).model_dump_json()
    token = create_access_token(7)
    with patch.object(auth, "redis_client", state), patch.object(auth, "redis_cache_client", cache):
        user = await auth.get_current_user(creds(token))
        await auth.revoke_token(decode_token(token), token)
        await auth.invalidate_user_cache(7)
    assert user.id == 7
    state.exists.assert_awaited_once()
    state.set.assert_awaited_once()          # 黑名單寫入狀態 Redis
    cache.get.assert_awaited_once_with("user:7")
    cache.delete.assert_awaited_once_with("user:7")
    cache.exists.assert_not_called()
    state.get.assert_not_called()


def test_redis_clients_retry_once_on_connection_error_only():
    """Redis 重啟後連線池中的舊連線會 ConnectionError：重試一次；逾時不重試。"""
    from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError

    from app.database import redis_cache_client, redis_client

    for client in (redis_client, redis_cache_client):
        retry = client.connection_pool.connection_kwargs["retry"]
        assert retry._retries == 1
        # 實際決定是否重試的是 Retry 物件的 supported_errors（預設含 TimeoutError）
        assert retry._supported_errors == (RedisConnectionError,)
        assert not issubclass(RedisTimeoutError, retry._supported_errors)
