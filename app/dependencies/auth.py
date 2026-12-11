"""
認證相關的 FastAPI dependency（全專案唯一版本）。

- 驗證 JWT 簽章、到期時間與 token 類型（純 CPU，不查 DB）
- 檢查 Redis 黑名單（登出、refresh token 輪替後的舊 token）
- 使用者資料快取於「快取 Redis」（TTL USER_CACHE_TTL 秒），快取未命中才查 DB
- 黑名單存在「狀態 Redis」（noeviction），不會因記憶體壓力被淘汰

Redis 故障策略：
- 黑名單查詢失敗 → fail-closed（503），寧可暫時無法使用，也不放行可能已登出的 token
- 黑名單寫入失敗（例如狀態 Redis 記憶體已滿而拒絕寫入）→ 503，登出 / refresh 不會假裝成功
- 使用者快取讀寫失敗 → 退回查 DB，僅記錄 log
"""
import hashlib
import logging
import time
from typing import Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from redis.exceptions import RedisError

from app.database import ReadSessionLocal, redis_cache_client, redis_client
from app.models.user import UserRole
from app.observability import context as request_context
from app.observability.metrics import REDIS_ERRORS
from app.repositories.user import user_repo
from app.schemas.user import User
from app.utils.security import decode_token

logger = logging.getLogger(__name__)

bearer = HTTPBearer()

USER_CACHE_TTL = 60  # 秒；停用帳號或變更角色後最多延遲這麼久生效，除非呼叫 invalidate_user_cache
_USER_CACHE_KEY = "user:{}"
_BLACKLIST_KEY = "bl:{}"


def _credentials_exception(detail: str = "Could not validate credentials") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _token_id(payload: dict, token: str) -> str:
    """黑名單 key 用的 token 識別碼：優先使用 jti，舊版無 jti 的 token 以雜湊代替。"""
    return payload.get("jti") or hashlib.sha256(token.encode()).hexdigest()


def decode_and_check_type(token: str, expected_type: str) -> dict:
    payload = decode_token(token)
    if payload is None or payload.get("type") != expected_type or payload.get("sub") is None:
        raise _credentials_exception()
    return payload


async def is_token_revoked(payload: dict, token: str) -> bool:
    try:
        return bool(await redis_client.exists(_BLACKLIST_KEY.format(_token_id(payload, token))))
    except RedisError as exc:
        REDIS_ERRORS.labels("token_blacklist").inc()
        logger.error("Token blacklist lookup failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service temporarily unavailable",
        )


async def revoke_token(payload: dict, token: str) -> None:
    """把 token 列入黑名單直到它原本的到期時間（之後 JWT 本身就失效，不必再保留）。"""
    remaining = int(payload.get("exp", 0) - time.time())
    if remaining <= 0:
        return
    try:
        await redis_client.set(_BLACKLIST_KEY.format(_token_id(payload, token)), "1", ex=remaining)
    except RedisError as exc:
        # 寫不進黑名單 = token 仍然有效。必須讓呼叫端失敗（登出回 503、refresh 不發新 token），
        # 不能回 200 讓使用者以為已經登出。
        REDIS_ERRORS.labels("token_blacklist").inc()
        logger.error("Token revocation failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication service temporarily unavailable, please retry",
        )


async def load_user(user_id: int) -> Optional[User]:
    """先讀 Redis 快取，未命中再查 DB 並回填。"""
    key = _USER_CACHE_KEY.format(user_id)
    try:
        cached = await redis_cache_client.get(key)
        if cached:
            return User.model_validate_json(cached)
    except RedisError as exc:
        REDIS_ERRORS.labels("user_cache").inc()
        logger.warning("User cache read failed, falling back to DB: %s", exc)

    # 只在快取未命中時取用連線，且查完立即歸還，不佔用到請求結束
    async with ReadSessionLocal() as db:
        db_user = await user_repo.get(db, id=user_id)
        if db_user is None:
            return None
        user = User.model_validate(db_user)

    try:
        await redis_cache_client.set(key, user.model_dump_json(), ex=USER_CACHE_TTL)
    except RedisError as exc:
        REDIS_ERRORS.labels("user_cache").inc()
        logger.warning("User cache write failed: %s", exc)
    return user


async def invalidate_user_cache(user_id: int) -> None:
    """變更使用者狀態（停用、改角色等）後呼叫，讓變更立即生效。"""
    await redis_cache_client.delete(_USER_CACHE_KEY.format(user_id))


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer),
) -> User:
    token = credentials.credentials
    payload = decode_and_check_type(token, "access")

    if await is_token_revoked(payload, token):
        raise _credentials_exception()

    user = await load_user(payload["sub"])
    if user is None or not user.is_active:
        raise _credentials_exception()
    request_context.set_user_id(user.id)  # 讓 access log / 錯誤 log 帶上 user_id
    return user


def require_role(*roles: UserRole):
    async def checker(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions",
            )
        return current_user

    return checker


require_seller = require_role(UserRole.SELLER)
require_seller_or_admin = require_role(UserRole.SELLER, UserRole.ADMIN)
