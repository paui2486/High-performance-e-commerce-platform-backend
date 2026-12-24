"""管理員停用帳號 / 調整角色（app/services/admin_users.py、app/dependencies/auth.py 的立即生效機制）。"""
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.routing import iter_route_contexts
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

from app.dependencies import auth
from app.main import app
from app.models.user import UserRole
from app.schemas.user import UserCreate
from app.services import admin_users
from app.utils.security import create_access_token, generate_temporary_password, verify_password
from tests.test_auth_dependency import creds, make_user


@pytest.fixture(autouse=True)
def _clear():
    auth._local_users.clear()
    yield
    auth._local_users.clear()


class MarkerRedis:
    """只有黑名單 / 變更標記的記憶體 Redis。"""
    def __init__(self):
        self.data = {}

    async def exists(self, *keys):
        return sum(k in self.data for k in keys)

    async def set(self, key, value, ex=None, **kw):
        self.data[key] = ex
        return True


# ---- 註冊 -----------------------------------------------------------------------------

def test_cannot_register_as_admin():
    data = dict(email="a@example.com", username="a", password="password1")
    with pytest.raises(ValidationError):
        UserCreate(**data, role="admin")
    assert UserCreate(**data, role="seller").role == UserRole.SELLER
    assert UserCreate(**data).role == UserRole.BUYER


@pytest.mark.asyncio
async def test_register_api_rejects_admin(client):
    with patch("app.ratelimit.get_settings", return_value=SimpleNamespace(RATE_LIMIT_ENABLED=False)):
        r = await client.post("/api/v1/auth/register", json={
            "email": "a@example.com", "username": "a", "password": "password1", "role": "admin"})
    assert r.status_code == 422


# ---- 權限 -----------------------------------------------------------------------------

def test_every_admin_route_requires_admin():
    routes = [r for r in iter_route_contexts(app.routes) if (r.path or "").startswith("/api/v1/admin")]
    assert len(routes) == 7
    for r in routes:
        assert auth.require_admin in [d.call for d in r.dependant.dependencies], r.path


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [UserRole.BUYER, UserRole.SELLER])
async def test_non_admin_is_forbidden(role):
    with pytest.raises(HTTPException) as e:
        await auth.require_admin(current_user=make_user(role=role))
    assert e.value.status_code == 403


# ---- 立即生效 --------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("db_user, expected", [
    (make_user(is_active=False), 401),
    (None, 401),
    (make_user(role=UserRole.SELLER), UserRole.SELLER),
])
async def test_change_marker_bypasses_every_cache(db_user, expected):
    state, cache = MarkerRedis(), AsyncMock()
    cache.get.return_value = make_user().model_dump_json()        # 快取仍是變更前的資料
    token = create_access_token(1)
    with patch.object(auth, "redis_client", state), patch.object(auth, "redis_cache_client", cache), \
         patch.object(auth, "ReadSessionLocal"), \
         patch.object(auth.user_repo, "get", AsyncMock(return_value=db_user)):
        assert (await auth.get_current_user(creds(token))).role == UserRole.BUYER    # 進入 L1
        await auth.mark_user_changed(1)
        if expected == 401:
            with pytest.raises(HTTPException) as e:
                await auth.get_current_user(creds(token))
            assert e.value.status_code == 401
        else:
            assert (await auth.get_current_user(creds(token))).role == expected
    cache.set.assert_not_called()


@pytest.mark.asyncio
async def test_marker_only_affects_that_user():
    state, cache = MarkerRedis(), AsyncMock()
    cache.get.return_value = make_user(id=2).model_dump_json()
    with patch.object(auth, "redis_client", state), patch.object(auth, "redis_cache_client", cache), \
         patch.object(auth, "ReadSessionLocal", side_effect=AssertionError("不應查 DB")):
        await auth.mark_user_changed(1)
        assert (await auth.get_current_user(creds(create_access_token(2)))).id == 2


def test_marker_outlives_every_user_cache():
    s = auth.get_settings()
    ttl = auth._user_changed_ttl()
    assert ttl > auth.USER_CACHE_TTL and ttl > s.USER_LOCAL_CACHE_TTL
    assert ttl > s.FLASH_PREWARM_LEAD_SECONDS + s.FLASH_PREWARM_HOLD_SECONDS


# ---- 變更流程 --------------------------------------------------------------------------

def _user(id, role=UserRole.BUYER, active=True):
    return SimpleNamespace(id=id, email=f"u{id}@example.com", username=f"u{id}", full_name=None, phone=None, address=None,
                           role=role, is_active=active, is_verified=False, token_version=0,
                           temporary_password_expires_at=None, hashed_password="old",
                           created_at=None, updated_at=None)


def _db(*locked):
    db = AsyncMock()
    db.info = {}
    db.add = MagicMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = list(locked)
    result.scalars.return_value.__iter__ = lambda self: iter(())
    result.scalar_one.return_value = 0
    db.execute.return_value = result
    return db


@pytest.mark.asyncio
@pytest.mark.parametrize("locked, actor, target, code", [
    ([_user(9, UserRole.ADMIN)], 9, 9, 409),                       # 自己
    ([_user(9, UserRole.ADMIN)], 9, 1, 404),                       # 目標不存在
    ([_user(8, UserRole.ADMIN), _user(1)], 9, 1, 403),             # 操作者剛被停用 / 降級
    ([_user(8, UserRole.ADMIN), _user(9, UserRole.ADMIN, False)], 9, 8, 403),
])
async def test_change_is_refused(locked, actor, target, code):
    db = _db(*locked)
    with pytest.raises(HTTPException) as e:
        await admin_users.change_user(db, actor, target, is_active=False)
    assert e.value.status_code == code
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_no_commit_when_marker_cannot_be_written():
    db, state = _db(_user(1), _user(9, UserRole.ADMIN)), AsyncMock()
    state.set.side_effect = RedisConnectionError("down")
    with patch.object(auth, "redis_client", state), patch.object(admin_users, "end_seller_sales", AsyncMock(return_value=[])):
        with pytest.raises(HTTPException) as e:
            await admin_users.change_user(db, 9, 1, is_active=False)
    assert e.value.status_code == 503
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_unchanged_state_writes_nothing():
    db = _db(_user(1), _user(9, UserRole.ADMIN))
    with patch.object(admin_users, "mark_user_changed", AsyncMock()) as mark:
        r = await admin_users.change_user(db, 9, 1, is_active=True)
    assert r.changed is False
    mark.assert_not_called(); db.add.assert_not_called(); db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_deactivate_marks_before_commit_and_audits():
    target = _user(1)
    db, order = _db(target, _user(9, UserRole.ADMIN)), []
    db.commit.side_effect = lambda: order.append("commit")
    with patch.object(admin_users, "mark_user_changed", AsyncMock(side_effect=lambda _: order.append("mark"))), \
         patch.object(admin_users, "invalidate_user_cache", AsyncMock(side_effect=RedisConnectionError("x"))), \
         patch.object(admin_users, "end_seller_sales", AsyncMock(return_value=[])):
        r = await admin_users.change_user(db, 9, 1, is_active=False, reason="fraud")
    assert r.changed and r.user.is_active is False
    assert order == ["mark", "commit"]
    assert target.token_version == 1        # 重新啟用後，停用前的 token 也不會恢復
    log = db.add.call_args.args[0]
    assert (log.actor_id, log.target_user_id, log.action, log.reason, log.details) == \
        (9, 1, "deactivate", "fraud", {"from": True, "to": False})


# ---- 重設密碼 --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reset_password_revokes_sessions_and_never_records_the_password(caplog):
    target, order = _user(1), []
    db = _db(target, _user(9, UserRole.ADMIN))
    db.commit.side_effect = lambda: order.append("commit")
    with caplog.at_level("DEBUG"), \
         patch.object(admin_users, "mark_user_changed", AsyncMock(side_effect=lambda _: order.append("mark"))), \
         patch.object(admin_users, "invalidate_user_cache", AsyncMock(side_effect=RedisConnectionError("x"))):
        r = await admin_users.reset_password(db, 9, 1, reason="stolen")
    assert order == ["mark", "commit"]
    assert verify_password(r.temporary_password, target.hashed_password)
    assert target.token_version == 1 and target.temporary_password_expires_at == r.expires_at
    assert timedelta(hours=23) < r.expires_at - datetime.now(timezone.utc) <= timedelta(hours=24)
    log = db.add.call_args.args[0]
    assert (log.actor_id, log.action, log.reason) == (9, "reset_password", "stolen")
    for text in (str(log.details), caplog.text):
        assert r.temporary_password not in text and target.hashed_password not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("actor, target", [(9, 9), (9, 8)])
async def test_admin_passwords_cannot_be_reset_by_api(actor, target):
    db = _db(_user(8, UserRole.ADMIN), _user(9, UserRole.ADMIN))
    with pytest.raises(HTTPException) as e:
        await admin_users.reset_password(db, actor, target)
    assert e.value.status_code == 409
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_host_command_can_reset_an_admin():
    db = _db(_user(8, UserRole.ADMIN))
    with patch.object(admin_users, "mark_user_changed", AsyncMock()), \
         patch.object(admin_users, "invalidate_user_cache", AsyncMock()):
        assert (await admin_users.reset_password(db, None, 8)).temporary_password
    db.commit.assert_awaited_once()


def test_temporary_passwords_are_unique_and_readable():
    seen = {generate_temporary_password() for _ in range(1000)}
    assert len(seen) == 1000
    assert all(re.fullmatch(r"([a-hjkmnp-z2-9]{4}-){3}[a-hjkmnp-z2-9]{4}", p) for p in seen)
