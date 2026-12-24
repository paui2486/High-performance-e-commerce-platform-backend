import asyncio
import logging
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Optional, Union

import bcrypt
from fastapi import HTTPException, status
from jose import JWTError, jwt

from app.config import get_settings
from app.observability.metrics import PASSWORD_HASH_REJECTED, PASSWORD_HASH_SECONDS, PASSWORD_HASH_WAIT

logger = logging.getLogger(__name__)

settings = get_settings()


def create_access_token(subject: Union[str, Any], expires_delta: timedelta = None,
                        token_version: int = 0) -> str:
    """建立 access token"""
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES)
    
    # 將 subject 轉換為整數再轉字串（確保格式一致）
    # jti：token 的唯一識別碼，登出時以它列入黑名單（app/dependencies/auth.py）
    # ver：users.token_version，改密碼 / 登出所有裝置後與 DB 不同，token 即失效
    to_encode = {"exp": expire, "sub": str(int(subject)), "type": "access",
                 "jti": secrets.token_urlsafe(16), "ver": token_version}
    encoded_jwt = jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
    return encoded_jwt


def create_refresh_token(subject: Union[str, Any], expires_delta: timedelta = None,
                        token_version: int = 0) -> str:
    """建立 refresh token"""
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(days=settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS)
    
    jti = secrets.token_urlsafe(32)
    to_encode = {"exp": expire, "sub": str(int(subject)), "type": "refresh", "jti": jti, "ver": token_version}
    encoded_jwt = jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
    return encoded_jwt


_TEMP_PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"      # 不含易混淆的 i l o 0 1


def generate_temporary_password() -> str:
    """16 個隨機字元（約 79 bits，無法猜中），每 4 個一組方便口述或抄寫。"""
    return "-".join("".join(secrets.choice(_TEMP_PASSWORD_ALPHABET) for _ in range(4)) for _ in range(4))


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """同步驗證密碼（bcrypt）。請改用 verify_password_async，避免阻塞 event loop。"""
    try:
        return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))
    except (ValueError, TypeError) as exc:
        # 雜湊格式錯誤（例如資料庫中的舊資料）：視為驗證失敗，不讓登入回 500
        logger.warning("Password hash could not be checked: %s", exc)
        return False


def get_password_hash(password: str, rounds: Optional[int] = None) -> str:
    """同步雜湊密碼（bcrypt，cost = BCRYPT_ROUNDS）。請改用 get_password_hash_async。"""
    salt = bcrypt.gensalt(rounds=rounds or settings.BCRYPT_ROUNDS)
    return bcrypt.hashpw(password.encode("utf-8"), salt).decode("utf-8")


def hash_rounds(hashed_password: str) -> Optional[int]:
    """bcrypt 雜湊（$2b$12$...）中的 cost；不是 bcrypt 格式回傳 None。"""
    parts = hashed_password.split("$")
    if len(parts) >= 4 and parts[1] in ("2a", "2b", "2y") and parts[2].isdigit():
        return int(parts[2])
    return None


def needs_rehash(hashed_password: str) -> bool:
    """cost 與目前的 BCRYPT_ROUNDS 不同時，登入成功後重新雜湊（調整 cost 後逐步套用到既有帳號）。"""
    rounds = hash_rounds(hashed_password)
    return rounds is not None and rounds != settings.BCRYPT_ROUNDS


def decode_token(token: str) -> Optional[dict]:
    """
    解碼 JWT token
    自動將 sub 轉換為整數
    """
    try:
        payload = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
        
        # 將 sub 轉換為整數（如果存在）
        if 'sub' in payload:
            try:
                payload['sub'] = int(payload['sub'])
            except (ValueError, TypeError):
                pass  # 如果無法轉換，保持原樣
        
        return payload
    except JWTError:
        return None


# ---- 密碼雜湊的 CPU 隔離與限流 ---------------------------------------------
#
# bcrypt cost 12 每次約 230 ms 的純 CPU 運算。原本丟進 FastAPI 預設的 threadpool（每個 worker 40 條執行緒）：
# 登入尖峰時數十個 bcrypt 同時搶 4 顆 CPU，同時段的商品詳情從約 1,700 RPS 掉到 177 RPS（p50 180 ms），
# 登入本身也排隊到數秒。改成：
# 1. 專用執行緒池，執行緒的 nice 調為 PASSWORD_HASH_NICE（Linux 的 nice 是 per-thread）：
#    CPU 有空時 bcrypt 照樣吃滿（登入吞吐不變），API 請求需要 CPU 時排程器優先給 nice 0 的 event loop。
# 2. 每個 worker 同時最多 PASSWORD_HASH_THREADS 個 bcrypt；等待名額超過 PASSWORD_HASH_QUEUE_TIMEOUT 秒
#    直接 503 + Retry-After，不讓登入在 app 內無限排隊（client 逾時重送只會讓佇列更長）。

def _lower_thread_priority() -> None:
    try:
        os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), settings.PASSWORD_HASH_NICE)
    except (OSError, AttributeError) as exc:   # 非 Linux 或不允許：照常執行，只是沒有降低優先權
        logger.warning("Could not lower password hashing thread priority: %s", exc)


_executor = ThreadPoolExecutor(
    max_workers=settings.PASSWORD_HASH_THREADS,
    thread_name_prefix="pwhash",
    initializer=_lower_thread_priority,
)
_slots: Optional[asyncio.Semaphore] = None
_dummy_hash: Optional[str] = None


def _get_slots() -> asyncio.Semaphore:
    global _slots
    if _slots is None:
        _slots = asyncio.Semaphore(settings.PASSWORD_HASH_THREADS)
    return _slots


async def _run_hashing(op: str, fn, *args):
    slots = _get_slots()
    waited = time.perf_counter()
    try:
        await asyncio.wait_for(slots.acquire(), timeout=settings.PASSWORD_HASH_QUEUE_TIMEOUT)
    except asyncio.TimeoutError:
        PASSWORD_HASH_REJECTED.labels(op).inc()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service is busy, please retry shortly",
            headers={"Retry-After": "2"},
        )
    PASSWORD_HASH_WAIT.labels(op).observe(time.perf_counter() - waited)
    try:
        started = time.perf_counter()
        result = await asyncio.get_running_loop().run_in_executor(_executor, fn, *args)
        PASSWORD_HASH_SECONDS.labels(op).observe(time.perf_counter() - started)
        return result
    finally:
        slots.release()


async def verify_password_async(plain_password: str, hashed_password: str) -> bool:
    """在專用、低優先權的執行緒池驗證密碼；忙碌時 503（見上方說明）。"""
    return await _run_hashing("verify", verify_password, plain_password, hashed_password)


async def get_password_hash_async(password: str) -> str:
    """在專用、低優先權的執行緒池雜湊密碼；忙碌時 503。"""
    return await _run_hashing("hash", get_password_hash, password)


async def verify_dummy_password_async(plain_password: str) -> None:
    """
    帳號不存在時也做一次同成本的 bcrypt，回應時間與「密碼錯誤」相同。
    原本帳號不存在時直接回 401（約 5 ms），密碼錯誤要 230 ms 以上，量回應時間就能判斷帳號是否存在。
    """
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = await _run_hashing("hash", get_password_hash, secrets.token_urlsafe(16))
    await _run_hashing("verify", verify_password, plain_password, _dummy_hash)
