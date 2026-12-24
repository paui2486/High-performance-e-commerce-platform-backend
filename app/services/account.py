"""
使用者自己的帳號安全操作：修改密碼、登出所有裝置。

- users.token_version +1，先前發出的 access / refresh token 全部失效（token 帶著發出時的版本，見 dependencies/auth.py）。
  用版本而不是「某時間之前發出的都無效」：不受各主機時鐘誤差影響，與登入 / refresh 同時發生時也不會漏掉。
- commit 前先標記使用者已變更（mark_user_changed），所有 worker 立即生效；標記失敗就不變更（503），
  不會出現「顯示已登出，舊 token 卻還能用」。
"""
import logging

from fastapi import HTTPException, status
from redis.exceptions import RedisError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies.auth import invalidate_user_cache, mark_user_changed
from app.models.user import User
from app.schemas.user import Token
from app.utils.security import (
    create_access_token, create_refresh_token, get_password_hash_async, verify_password_async,
)

logger = logging.getLogger(__name__)


def issue_tokens(user_id: int, token_version: int) -> Token:
    return Token(
        access_token=create_access_token(user_id, token_version=token_version),
        refresh_token=create_refresh_token(user_id, token_version=token_version),
        token_type="bearer",
    )


async def _commit_new_version(db: AsyncSession, user_id: int, action: str) -> None:
    await mark_user_changed(user_id)
    await db.commit()
    try:
        await invalidate_user_cache(user_id)
    except RedisError as exc:       # 標記仍在，不影響生效；快取的舊資料會比標記先過期
        logger.warning("User cache invalidation failed: %s", exc)
    logger.info("user sessions revoked", extra={"fields": {"target_user_id": user_id, "action": action}})


async def change_password(db: AsyncSession, user_id: int, current: str, new: str) -> Token:
    """修改密碼並登出所有裝置，回傳給目前裝置使用的新 token。"""
    if new == current:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "New password must be different from the current password")
    old_hash = (await db.execute(
        select(User.hashed_password).where(User.id == user_id, User.is_active.is_(True)))).scalar_one_or_none()
    await db.rollback()             # bcrypt 期間（兩次約 0.5 秒）不佔住 DB 連線
    # 400 而不是 401：client 收到 401 會以為 token 過期而去 refresh
    if old_hash is None or not await verify_password_async(current, old_hash):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Current password is incorrect")
    new_hash = await get_password_hash_async(new)

    # 驗證的是 old_hash，所以只有密碼還是它的時候才能更新：兩個同時進行的修改只有一個成功
    version = (await db.execute(
        update(User)
        .where(User.id == user_id, User.is_active.is_(True), User.hashed_password == old_hash)
        .values(hashed_password=new_hash, token_version=User.token_version + 1)
        .returning(User.token_version)
        .execution_options(synchronize_session=False)
    )).scalar_one_or_none()
    if version is None:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Account was changed by another request, please retry")
    await _commit_new_version(db, user_id, "change_password")
    return issue_tokens(user_id, version)


async def logout_all(db: AsyncSession, user_id: int) -> None:
    """登出所有裝置，包括目前這一台。"""
    await db.execute(
        update(User).where(User.id == user_id).values(token_version=User.token_version + 1)
        .execution_options(synchronize_session=False))
    await _commit_new_version(db, user_id, "logout_all")
