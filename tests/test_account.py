"""修改密碼、登出所有裝置（app/services/account.py）與 token 版本檢查（app/dependencies/auth.py）。"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import bcrypt
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.dialects import postgresql

from app.dependencies import auth
from app.main import app
from app.routers import auth as auth_router
from app.schemas.user import PasswordChange, User
from app.services import account
from app.utils.security import create_access_token, create_refresh_token, decode_token, verify_password
from tests.test_auth_dependency import creds, make_user

OLD_HASH = bcrypt.hashpw(b"old-password", bcrypt.gensalt(4)).decode()


@pytest.fixture(autouse=True)
def _clear():
    auth._local_users.clear()
    yield
    auth._local_users.clear()


def _redis(cached=None, exists=0):
    state, cache = AsyncMock(), AsyncMock()
    state.exists.return_value = exists
    cache.get.return_value = cached
    return state, cache


async def _authenticate(token, cached=None, db_user=None, exists=0):
    state, cache = _redis(cached, exists)
    with patch.object(auth, "redis_client", state), patch.object(auth, "redis_cache_client", cache), \
         patch.object(auth, "ReadSessionLocal"), \
         patch.object(auth.user_repo, "get", AsyncMock(return_value=db_user)) as get:
        return await auth.get_current_user(creds(token)), get


# ---- token 版本 ------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_token_older_than_user_version_is_rejected():
    with pytest.raises(HTTPException) as e:
        await _authenticate(create_access_token(1, token_version=1), make_user(token_version=2).model_dump_json())
    assert e.value.status_code == 401


@pytest.mark.asyncio
async def test_token_newer_than_cache_rereads_the_database():
    """剛重新登入、快取仍是舊版本：不可誤擋；DB 也沒有這個版本才拒絕。"""
    token, stale = create_access_token(1, token_version=2), make_user(token_version=1).model_dump_json()
    user, get = await _authenticate(token, stale, make_user(token_version=2))
    assert user.token_version == 2 and get.await_count == 1
    auth._local_users.clear()
    with pytest.raises(HTTPException) as e:
        await _authenticate(token, stale, make_user(token_version=1))
    assert e.value.status_code == 401


@pytest.mark.asyncio
async def test_token_without_version_is_valid_until_first_change():
    token = create_access_token(1)
    payload = {k: v for k, v in decode_token(token).items() if k != "ver"}      # 升級前發出的 token
    with patch.object(auth, "decode_token", return_value=payload):
        assert (await _authenticate(token, make_user(token_version=0).model_dump_json()))[0].id == 1
        auth._local_users.clear()
        with pytest.raises(HTTPException):
            await _authenticate(token, make_user(token_version=1).model_dump_json())


@pytest.mark.asyncio
async def test_cache_written_by_old_version_is_a_miss():
    """舊版 app 寫入的快取沒有 token_version：不可當成 0 而放行已失效的 token。"""
    old_format = User(**make_user().model_dump()).model_dump_json()
    assert "token_version" not in old_format
    with pytest.raises(HTTPException) as e:
        await _authenticate(create_access_token(1), old_format, make_user(token_version=1))
    assert e.value.status_code == 401


@pytest.mark.asyncio
async def test_refresh_with_old_version_is_rejected():
    token = create_refresh_token(1, token_version=1)
    with patch.object(auth_router, "consume_token", AsyncMock(return_value=True)), \
         patch.object(auth_router, "load_user", AsyncMock(return_value=make_user(token_version=2))) as load:
        with pytest.raises(HTTPException) as e:
            await auth_router.refresh_token(creds(token))
        assert e.value.status_code == 401
        load.return_value = make_user(token_version=1)
        new = await auth_router.refresh_token(creds(token))
    assert decode_token(new.access_token)["ver"] == decode_token(new.refresh_token)["ver"] == 1


@pytest.mark.asyncio
async def test_me_does_not_expose_token_version(client):
    app.dependency_overrides[auth.get_current_user] = lambda: make_user(token_version=5)
    try:
        r = await client.get("/api/v1/auth/me")
    finally:
        app.dependency_overrides.pop(auth.get_current_user)
    assert r.status_code == 200 and r.json()["id"] == 1 and "token_version" not in r.json()


# ---- 修改密碼 / 登出所有裝置 ---------------------------------------------------------------

class _DB:
    def __init__(self, *results):
        self.results, self.log, self.statements = list(results), [], []

    async def execute(self, stmt):
        self.statements.append(stmt)
        self.log.append("execute")
        value = self.results.pop(0) if self.results else None
        return MagicMock(scalar_one_or_none=lambda: value, rowcount=1)

    async def commit(self):
        self.log.append("commit")

    async def rollback(self):
        self.log.append("rollback")


@pytest.fixture
def effects():
    with patch.object(account, "mark_user_changed", AsyncMock()) as mark, \
         patch.object(account, "invalidate_user_cache", AsyncMock()) as invalidate:
        yield SimpleNamespace(mark=mark, invalidate=invalidate)


@pytest.mark.asyncio
async def test_change_password_revokes_everything_and_returns_new_tokens(effects):
    db = _DB(OLD_HASH, 4)
    effects.mark.side_effect = lambda _: db.log.append("mark")
    effects.invalidate.side_effect = lambda _: db.log.append("invalidate")
    tokens = await account.change_password(db, 1, "old-password", "new-password")
    # bcrypt 前先歸還連線；標記在 commit 之前、清快取在 commit 之後
    assert db.log == ["execute", "rollback", "execute", "mark", "commit", "invalidate"]
    compiled = db.statements[1].compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "token_version=(users.token_version + " in sql and "users.hashed_password = " in sql
    assert verify_password("new-password", compiled.params["hashed_password"])
    assert OLD_HASH in compiled.params.values()
    assert decode_token(tokens.access_token)["ver"] == decode_token(tokens.refresh_token)["ver"] == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("stored, current, new, code", [
    (OLD_HASH, "wrong-password", "new-password", 400),
    (OLD_HASH, "old-password", "old-password", 400),
    (None, "old-password", "new-password", 400),            # 帳號同時被停用
])
async def test_change_password_rejected(effects, stored, current, new, code):
    db = _DB(stored)
    with pytest.raises(HTTPException) as e:
        await account.change_password(db, 1, current, new)
    assert e.value.status_code == code
    assert "commit" not in db.log
    effects.mark.assert_not_called()


@pytest.mark.asyncio
async def test_concurrent_password_change_is_409(effects):
    db = _DB(OLD_HASH, None)
    with pytest.raises(HTTPException) as e:
        await account.change_password(db, 1, "old-password", "new-password")
    assert e.value.status_code == 409 and "commit" not in db.log


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [
    lambda db: account.change_password(db, 1, "old-password", "new-password"),
    lambda db: account.logout_all(db, 1),
])
async def test_nothing_is_committed_when_redis_is_down(call):
    db, (state, _) = _DB(OLD_HASH, 1), _redis()
    state.set.side_effect = RedisConnectionError("down")
    with patch.object(auth, "redis_client", state), pytest.raises(HTTPException) as e:
        await call(db)
    assert e.value.status_code == 503 and "commit" not in db.log


@pytest.mark.asyncio
async def test_logout_all_survives_cache_failure(effects):
    db = _DB()
    effects.invalidate.side_effect = RedisConnectionError("cache down")     # 標記已寫入，仍然生效
    await account.logout_all(db, 1)
    assert db.log == ["execute", "commit"]
    assert "token_version=(users.token_version + " in str(db.statements[0])


@pytest.mark.parametrize("password, ok", [
    ("short", False), ("12345678", True), ("a" * 72, True), ("a" * 73, False), ("密" * 24, True), ("密" * 25, False)])
def test_new_password_length(password, ok):
    if ok:
        assert PasswordChange(current_password="x", new_password=password).new_password == password
    else:
        with pytest.raises(ValidationError):
            PasswordChange(current_password="x", new_password=password)


@pytest.mark.asyncio
async def test_rehash_does_not_overwrite_a_changed_password():
    """登入後的重新雜湊只在密碼仍是剛驗證的那一個時寫入，不會把新密碼蓋回舊密碼。"""
    db = _DB()
    session = MagicMock()
    session.return_value.__aenter__ = AsyncMock(return_value=db)
    session.return_value.__aexit__ = AsyncMock(return_value=False)
    with patch.object(auth_router, "SessionLocal", session):
        await auth_router._rehash_password(7, "old-password", OLD_HASH)
    assert "commit" in db.log
    compiled = db.statements[0].compile(dialect=postgresql.dialect())
    assert "users.hashed_password = " in str(compiled).split("WHERE")[1]
    assert OLD_HASH in compiled.params.values()


# ---- 臨時密碼 --------------------------------------------------------------------------

def _row(hours=1, active=True, stored=OLD_HASH):
    expires = None if hours is None else datetime.now(timezone.utc) + timedelta(hours=hours)
    return SimpleNamespace(id=1, hashed_password=stored, is_active=active, temporary_password_expires_at=expires)


class _ExchangeDB(_DB):
    async def execute(self, stmt):
        result = await super().execute(stmt)
        result.one_or_none = result.scalar_one_or_none
        return result


@pytest.mark.asyncio
async def test_exchange_sets_the_new_password_and_clears_the_temporary_flag(effects):
    db = _ExchangeDB(_row(), 6)
    tokens = await account.exchange_temporary_password(db, "u", "old-password", "new-password")
    assert decode_token(tokens.access_token)["ver"] == 6
    compiled = db.statements[1].compile(dialect=postgresql.dialect())
    assert compiled.params["temporary_password_expires_at"] is None
    assert verify_password("new-password", compiled.params["hashed_password"])
    effects.mark.assert_awaited_once_with(1)


@pytest.mark.asyncio
@pytest.mark.parametrize("row, temporary, new, code", [
    (None, "old-password", "new-password", 401),
    (_row(hours=None), "old-password", "new-password", 401),       # 一般密碼：即使正確也不接受
    (_row(), "wrong", "new-password", 401),
    (_row(active=False), "old-password", "new-password", 400),
    (_row(hours=-1), "old-password", "new-password", 403),
    (_row(), "old-password", "old-password", 400),
])
async def test_exchange_rejected(effects, row, temporary, new, code):
    db = _ExchangeDB(row)
    with pytest.raises(HTTPException) as e:
        await account.exchange_temporary_password(db, "u", temporary, new)
    assert e.value.status_code == code and "commit" not in db.log


@pytest.mark.asyncio
@pytest.mark.parametrize("hours, detail", [(1, "Password change required"), (-1, "Temporary password has expired")])
async def test_login_with_temporary_password_never_issues_tokens(hours, detail):
    row = _row(hours)
    row.token_version = 0
    with patch.object(auth_router.user_repo, "get_by_username", AsyncMock(return_value=row)), \
         patch.object(auth_router.ratelimit, "check_login_allowed", AsyncMock()), \
         patch.object(auth_router.ratelimit, "clear_login_failures", AsyncMock()), \
         patch.object(auth_router, "_rehash_password", AsyncMock()) as rehash:
        with pytest.raises(HTTPException) as e:
            await auth_router.login(username="u", password="old-password", db=_DB())
    assert (e.value.status_code, e.value.detail) == (403, detail)
    rehash.assert_not_called()
