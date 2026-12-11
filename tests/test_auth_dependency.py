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
    with patch.object(auth, "redis_client", m):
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
