"""密碼雜湊：低優先權執行緒池、佇列逾時 503、cost 調整後重新雜湊、帳號不存在時的時間一致性。"""
import asyncio
import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bcrypt
import pytest
from fastapi import HTTPException

from app.routers import auth as auth_router
from app.utils import security


@pytest.fixture(autouse=True)
def fresh_slots():
    # Semaphore 綁定 event loop；pytest-asyncio 每個測試一個新 loop
    security._slots = None
    security._dummy_hash = None
    with patch.object(security.settings, "BCRYPT_ROUNDS", 10):
        yield
    security._slots = None
    security._dummy_hash = None


def test_hash_rounds_and_needs_rehash():
    h12 = bcrypt.hashpw(b"x", bcrypt.gensalt(12)).decode()
    h10 = bcrypt.hashpw(b"x", bcrypt.gensalt(10)).decode()
    assert security.hash_rounds(h12) == 12 and security.hash_rounds(h10) == 10
    assert security.needs_rehash(h12) is True          # 目前設定為 10
    assert security.needs_rehash(h10) is False
    for bad in ("", "plain", "$argon2id$v=19$m=65536", "$2b$xx$abc"):
        assert security.hash_rounds(bad) is None and security.needs_rehash(bad) is False


def test_new_hashes_use_configured_rounds():
    assert security.hash_rounds(security.get_password_hash("pw")) == 10


def test_malformed_stored_hash_is_a_failed_login_not_a_500():
    assert security.verify_password("pw", "not-a-bcrypt-hash") is False


@pytest.mark.asyncio
async def test_hashing_threads_run_at_lower_priority():
    nice = await asyncio.get_running_loop().run_in_executor(
        security._executor, lambda: os.getpriority(os.PRIO_PROCESS, threading.get_native_id()))
    assert nice == security.settings.PASSWORD_HASH_NICE
    assert os.getpriority(os.PRIO_PROCESS, threading.get_native_id()) == 0   # event loop 執行緒不受影響


@pytest.mark.asyncio
async def test_concurrency_is_bounded_and_overflow_gets_503():
    running, peak = 0, 0
    lock = threading.Lock()

    def slow_verify(*_):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.2)
        with lock:
            running -= 1
        return True

    with patch.object(security, "verify_password", slow_verify), \
         patch.object(security.settings, "PASSWORD_HASH_QUEUE_TIMEOUT", 0.3):
        results = await asyncio.gather(
            *(security.verify_password_async("pw", "h") for _ in range(8)), return_exceptions=True)
    ok = [r for r in results if r is True]
    rejected = [r for r in results if isinstance(r, HTTPException)]
    assert peak <= security.settings.PASSWORD_HASH_THREADS
    # 2 個名額 × 每個 0.2 s：0.3 s 內最多再接手一輪，其餘 503
    assert len(ok) == 4 and len(rejected) == 4
    assert all(r.status_code == 503 and r.headers["Retry-After"] for r in rejected)


@pytest.mark.asyncio
async def test_slot_released_when_hashing_raises():
    def boom(*_):
        raise RuntimeError("x")

    with patch.object(security, "verify_password", boom):
        for _ in range(5):
            with pytest.raises(RuntimeError):
                await security.verify_password_async("pw", "h")
    assert security._get_slots()._value == security.settings.PASSWORD_HASH_THREADS


@pytest.mark.asyncio
async def test_unknown_user_takes_as_long_as_wrong_password():
    stored = security.get_password_hash("right")
    await security.verify_dummy_password_async("warmup")   # 第一次會產生 dummy hash

    async def timed(coro_fn, n=5):
        t = time.perf_counter()
        for _ in range(n):
            await coro_fn()
        return (time.perf_counter() - t) / n

    wrong = await timed(lambda: security.verify_password_async("wrong", stored))
    unknown = await timed(lambda: security.verify_dummy_password_async("wrong"))
    assert 0.6 < unknown / wrong < 1.6, (unknown, wrong)


# ---- 登入路由 ----------------------------------------------------------------

def _db():
    return SimpleNamespace(rollback=AsyncMock())


@pytest.fixture
def no_ratelimit():
    with patch.object(auth_router.ratelimit, "check_login_allowed", AsyncMock()), \
         patch.object(auth_router.ratelimit, "record_login_failure", AsyncMock()) as fail, \
         patch.object(auth_router.ratelimit, "clear_login_failures", AsyncMock()):
        yield fail


@pytest.mark.asyncio
async def test_login_unknown_user_does_dummy_bcrypt(no_ratelimit):
    with patch.object(auth_router.user_repo, "get_by_username", AsyncMock(return_value=None)), \
         patch.object(auth_router, "verify_dummy_password_async", AsyncMock()) as dummy:
        with pytest.raises(HTTPException) as e:
            await auth_router.login(username="ghost", password="pw", db=_db())
    assert e.value.status_code == 401
    dummy.assert_awaited_once_with("pw")
    no_ratelimit.assert_awaited_once()


@pytest.mark.asyncio
async def test_login_rehashes_when_cost_changed(no_ratelimit):
    old = bcrypt.hashpw(b"pw", bcrypt.gensalt(11)).decode()
    user = SimpleNamespace(id=7, hashed_password=old, is_active=True, token_version=3, temporary_password_expires_at=None)
    with patch.object(auth_router.user_repo, "get_by_username", AsyncMock(return_value=user)), \
         patch.object(auth_router, "_rehash_password", AsyncMock()) as rehash:
        token = await auth_router.login(username="u", password="pw", db=_db())
        assert security.decode_token(token.access_token)["ver"] == 3
        rehash.assert_awaited_once_with(7, "pw", old)
        user.hashed_password = security.get_password_hash("pw")   # 已是目前的 cost
        await auth_router.login(username="u", password="pw", db=_db())
        rehash.assert_awaited_once()


@pytest.mark.asyncio
async def test_rehash_failure_does_not_fail_login():
    with patch.object(auth_router, "get_password_hash_async", AsyncMock(side_effect=HTTPException(503))):
        await auth_router._rehash_password(7, "pw", "old")    # 不丟例外
