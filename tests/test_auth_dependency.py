import time
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from redis.exceptions import ConnectionError as RedisConnectionError

from app.dependencies import auth
from app.models.user import UserRole
from app.schemas.user import AuthUser as User
from app.utils.security import create_access_token, create_refresh_token, decode_token


def creds(token):
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def make_user(**kw):
    data = dict(id=1, email="a@example.com", username="a", role=UserRole.BUYER, is_active=True, is_verified=False,
                token_version=0)
    data.update(kw)
    return User(**data)


class _SplitRedis:
    """狀態 Redis（黑名單）與快取 Redis（使用者快取）分開的正式環境配置；屬性轉給對應的 mock。"""

    def __init__(self):
        self.state, self.cache = AsyncMock(), AsyncMock()
        self.state.exists.return_value = 0
        self.cache.get.return_value = None

    exists = property(lambda self: self.state.exists)
    set = property(lambda self: self.state.set)
    get = property(lambda self: self.cache.get)


@pytest.fixture(autouse=True)
def _clear_local_user_cache():
    auth._local_users.clear()
    yield
    auth._local_users.clear()


@pytest.fixture
def redis_mock():
    m = _SplitRedis()
    with patch.object(auth, "redis_client", m.state), patch.object(auth, "redis_cache_client", m.cache):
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


# ---- 已登入請求的 Redis 指令數 ------------------------------------------------------------

@pytest.mark.asyncio
async def test_local_cache_hit_needs_only_the_blacklist_check():
    """第二個請求起，使用者資料由 worker 記憶體提供：只剩一條 EXISTS，不再 GET 快取 Redis。"""
    state, cache = AsyncMock(), AsyncMock()
    state.exists.return_value = 0
    cache.get.return_value = make_user(id=3).model_dump_json()
    with patch.object(auth, "redis_client", state), patch.object(auth, "redis_cache_client", cache):
        for _ in range(5):
            assert (await auth.get_current_user(creds(create_access_token(3)))).id == 3
    assert state.exists.await_count == 5      # 黑名單每次都查
    assert cache.get.await_count == 1         # 只有第一次


@pytest.mark.asyncio
async def test_revoked_token_is_rejected_even_when_user_is_cached_locally(redis_mock):
    redis_mock.get.return_value = make_user().model_dump_json()
    await auth.get_current_user(creds(create_access_token(1)))   # 進 L1
    redis_mock.exists.return_value = 1
    with pytest.raises(HTTPException) as exc:
        await auth.get_current_user(creds(create_access_token(1)))
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_blacklist_failure_is_503_even_with_local_hit(redis_mock):
    redis_mock.get.return_value = make_user().model_dump_json()
    await auth.get_current_user(creds(create_access_token(1)))
    redis_mock.exists.side_effect = RedisConnectionError("down")
    with pytest.raises(HTTPException) as exc:
        await auth.get_current_user(creds(create_access_token(1)))
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_local_cache_expires_and_invalidation_clears_it(redis_mock):
    redis_mock.get.return_value = make_user().model_dump_json()
    with patch.object(auth, "get_settings",
                      return_value=type("S", (), {"USER_LOCAL_CACHE_TTL": 0.05, "USER_LOCAL_CACHE_MAX": 100})):
        await auth.get_current_user(creds(create_access_token(1)))
        assert auth._local_get(1) is not None
        import asyncio
        await asyncio.sleep(0.06)
        assert auth._local_get(1) is None                         # 過期

        await auth.get_current_user(creds(create_access_token(1)))
        redis_mock.get.return_value = make_user(is_active=False).model_dump_json()
        await auth.invalidate_user_cache(1)                       # 停用帳號後呼叫
        with pytest.raises(HTTPException) as exc:
            await auth.get_current_user(creds(create_access_token(1)))
    assert exc.value.status_code == 401


def test_local_cache_is_bounded_and_can_be_disabled():
    settings = type("S", (), {"USER_LOCAL_CACHE_TTL": 5.0, "USER_LOCAL_CACHE_MAX": 100})
    with patch.object(auth, "get_settings", return_value=settings):
        for i in range(250):
            auth._local_put(make_user(id=i))
    assert len(auth._local_users) == 100
    assert auth._local_get(0) is None and auth._local_get(249) is not None   # 先淘汰最舊的

    auth._local_users.clear()
    with patch.object(auth, "get_settings", return_value=type("S", (), {"USER_LOCAL_CACHE_TTL": 0, "USER_LOCAL_CACHE_MAX": 100})):
        auth._local_put(make_user(id=1))
    assert auth._local_users == {}


class _FakePipeline:
    def __init__(self, owner, results):
        self.owner, self.results, self.queued = owner, results, []

    def exists(self, *keys):
        self.queued.append(("EXISTS", *keys))

    def get(self, key):
        self.queued.append(("GET", key))

    def set(self, key, value, ex=None):
        self.queued.append(("SET", key, ex))

    async def execute(self, raise_on_error=True):
        self.owner.executed.append((list(self.queued), raise_on_error))
        if isinstance(self.results, Exception):
            raise self.results
        return self.results


class _SharedRedis:
    """黑名單與快取同一台 Redis（REDIS_CACHE_HOST 未設定）：應以一個 pipeline 一次送出。"""

    def __init__(self, results):
        self.results, self.executed = results, []
        self.exists = AsyncMock(side_effect=AssertionError("應走 pipeline"))
        self.get = AsyncMock(side_effect=AssertionError("應走 pipeline"))
        self.set = AsyncMock()

    def pipeline(self, transaction=True):
        assert transaction is False
        return _FakePipeline(self, self.results)


@pytest.mark.asyncio
async def test_shared_redis_uses_one_pipeline_round_trip():
    token = create_access_token(5)
    jti = decode_token(token)["jti"]
    r = _SharedRedis([0, make_user(id=5).model_dump_json()])
    with patch.object(auth, "redis_client", r), patch.object(auth, "redis_cache_client", r):
        user = await auth.get_current_user(creds(token))
    assert user.id == 5
    assert r.executed == [([("EXISTS", f"bl:{jti}", "bl:user:5"), ("GET", "user:5")], False)]


@pytest.mark.asyncio
async def test_shared_redis_cache_error_falls_back_to_db_but_blacklist_error_is_503():
    from redis.exceptions import ResponseError

    # GET 失敗（例如 ACL 拒絕）→ 查 DB
    r = _SharedRedis([0, ResponseError("NOPERM")])
    with patch.object(auth, "redis_client", r), patch.object(auth, "redis_cache_client", r), \
         patch.object(auth, "ReadSessionLocal"), \
         patch.object(auth.user_repo, "get", new_callable=AsyncMock, return_value=make_user(id=2)):
        assert (await auth.get_current_user(creds(create_access_token(2)))).id == 2
    auth._local_users.clear()

    # EXISTS 失敗 → fail-closed
    r = _SharedRedis([ResponseError("NOPERM"), None])
    with patch.object(auth, "redis_client", r), patch.object(auth, "redis_cache_client", r):
        with pytest.raises(HTTPException) as exc:
            await auth.get_current_user(creds(create_access_token(2)))
    assert exc.value.status_code == 503

    # 連線層級失敗 → 503
    r = _SharedRedis(RedisConnectionError("down"))
    with patch.object(auth, "redis_client", r), patch.object(auth, "redis_cache_client", r):
        with pytest.raises(HTTPException) as exc:
            await auth.get_current_user(creds(create_access_token(2)))
    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_revoke_tokens_writes_access_and_refresh_in_one_pipeline():
    access, refresh = create_access_token(1), create_refresh_token(1)
    r = _SharedRedis([True, True])
    with patch.object(auth, "redis_client", r):
        await auth.revoke_tokens([(decode_token(access), access), (decode_token(refresh), refresh)])
    (cmds, _), = r.executed
    assert [c[1] for c in cmds] == [f"bl:{decode_token(access)['jti']}", f"bl:{decode_token(refresh)['jti']}"]
    assert all(c[0] == "SET" and c[2] > 0 for c in cmds)
    r.set.assert_not_called()


# ---- refresh token 原子消耗 ---------------------------------------------------------------

class _NxRedis:
    """只實作 SET NX 語意的記憶體 Redis：檢查與寫入在同一步完成，與真正的 Redis 相同。"""

    def __init__(self):
        self.data = {}

    async def set(self, key, value, ex=None, nx=False):
        import asyncio
        await asyncio.sleep(0.01)          # 讓並發請求真的交錯
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True


@pytest.mark.asyncio
async def test_consume_token_succeeds_only_once():
    token = create_refresh_token(1)
    payload = decode_token(token)
    r = _NxRedis()
    with patch.object(auth, "redis_client", r):
        assert await auth.consume_token(payload, token) is True
        assert await auth.consume_token(payload, token) is False
    assert f"bl:{payload['jti']}" in r.data


@pytest.mark.asyncio
async def test_concurrent_refresh_with_same_token_issues_only_one_new_pair():
    """同一個 refresh token 並發送出 5 次：只有 1 次換到新 token，其餘 401。"""
    import asyncio

    from app.routers import auth as auth_router

    token = create_refresh_token(1)
    r = _NxRedis()
    with patch.object(auth, "redis_client", r), \
         patch.object(auth_router, "load_user", AsyncMock(return_value=make_user())):
        results = await asyncio.gather(*[auth_router.refresh_token(creds(token)) for _ in range(5)],
                                       return_exceptions=True)
    ok = [x for x in results if not isinstance(x, Exception)]
    rejected = [x for x in results if isinstance(x, HTTPException) and x.status_code == 401]
    assert len(ok) == 1 and len(rejected) == 4


@pytest.mark.asyncio
async def test_refresh_fails_closed_when_redis_unavailable():
    from app.routers import auth as auth_router

    state = AsyncMock()
    state.set.side_effect = RedisConnectionError("down")
    with patch.object(auth, "redis_client", state):
        with pytest.raises(HTTPException) as exc:
            await auth_router.refresh_token(creds(create_refresh_token(1)))
    assert exc.value.status_code == 503
