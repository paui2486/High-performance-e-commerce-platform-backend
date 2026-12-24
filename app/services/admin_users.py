"""
管理員停用 / 啟用帳號、調整角色。

- 立即生效：commit 前先在狀態 Redis 標記「這個使用者剛變更」（auth.mark_user_changed），之後他的每個請求都
  直接查 DB、不信任任何快取，所有 worker 同時生效。標記失敗就不變更（503），不會出現「顯示已停用但仍能使用」。
- 不再能販售的帳號（停用，或角色不是賣家）：上架中的商品一併下架、未結束的秒殺提前結束。
  否則買家仍能付款，卻沒有人出貨。啟用 / 改回賣家時不會自動重新上架，被下架的商品 id 記在稽核紀錄。
- 重設密碼：產生臨時密碼並登出所有裝置。臨時密碼不能登入，只能由使用者換成新密碼，因此管理員不會知道最後的密碼。
  管理員帳號的密碼只能在主機上重設（app/jobs/reset_password.py），否則一個管理員能以另一個管理員的身分操作。
- 不能變更自己；所有變更都先鎖住全部有效的管理員並重新確認操作者仍是管理員，
  因此兩個管理員同時互相停用時只有一個成功，系統永遠至少有一個管理員。
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, status
from redis.exceptions import RedisError
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.dependencies.auth import invalidate_user_cache, mark_user_changed
from app.models.admin_audit import AdminAuditLog
from app.models.order import Order, OrderStatus
from app.models.product import Product
from app.models.user import User, UserRole
from app.schemas.admin import AdminActionResult, AdminPasswordReset, AdminUser
from app.services.flash_sale import end_seller_sales
from app.services.product_cache import invalidate_marked, mark_products_changed
from app.utils.security import generate_temporary_password, get_password_hash_async

logger = logging.getLogger(__name__)

_UNSHIPPED = (OrderStatus.PENDING, OrderStatus.PAID, OrderStatus.PROCESSING)


async def _lock_users(db: AsyncSession, actor_id: Optional[int], target_id: int) -> User:
    """鎖住所有有效管理員與目標（依 id 順序，避免互鎖），回傳目標。actor_id=None 為主機上的指令。"""
    rows = (await db.execute(
        select(User)
        .where(or_(User.id == target_id, and_(User.role == UserRole.ADMIN, User.is_active.is_(True))))
        .order_by(User.id)
        .with_for_update(key_share=True)        # 不擋住同時新增的訂單（外鍵只需要 KEY SHARE）
        .execution_options(populate_existing=True)
    )).scalars().all()
    by_id = {u.id: u for u in rows}
    if actor_id is not None:
        actor = by_id.get(actor_id)
        if actor is None or actor.role != UserRole.ADMIN or not actor.is_active:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient permissions")
        if actor_id == target_id:
            raise HTTPException(status.HTTP_409_CONFLICT, "Administrators cannot change their own account")
    if target_id not in by_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    return by_id[target_id]


async def _stop_selling(db: AsyncSession, seller_id: int) -> Dict[str, List[int]]:
    # 與結帳相同，依商品 id 順序鎖定，避免互鎖
    product_ids = list((await db.execute(
        select(Product.id).where(Product.seller_id == seller_id, Product.is_purchasable)
        .order_by(Product.id).with_for_update()
    )).scalars())
    if product_ids:
        await db.execute(update(Product).where(Product.id.in_(product_ids)).values(is_active=False)
                         .execution_options(synchronize_session=False))
        mark_products_changed(db, product_ids)
    return {"delisted_product_ids": product_ids, "ended_flash_sale_ids": await end_seller_sales(db, seller_id)}


async def _clear_user_cache(user_id: int) -> None:
    try:
        await invalidate_user_cache(user_id)
    except RedisError as exc:       # 標記仍在，不影響生效；快取的舊資料會比標記先過期
        logger.warning("User cache invalidation failed: %s", exc)


async def change_user(db: AsyncSession, actor_id: Optional[int], target_id: int, *, reason: Optional[str] = None,
                      is_active: Optional[bool] = None, role: Optional[UserRole] = None) -> AdminActionResult:
    """變更 is_active 或 role（擇一）。自行 commit：快取必須在 commit 之後才能清除。"""
    user = await _lock_users(db, actor_id, target_id)
    field, new = ("role", role) if role is not None else ("is_active", is_active)
    old = getattr(user, field)
    if old == new:
        result = AdminActionResult(user=AdminUser.model_validate(user), changed=False)
        await db.rollback()
        return result

    setattr(user, field, new)
    if is_active is False:
        user.token_version += 1         # 停用前發出的 token 永久失效，重新啟用後也不會恢復
    await db.flush()
    await db.refresh(user)
    stopped: Dict[str, List[int]] = {}
    open_orders = 0
    if not (user.is_active and user.role == UserRole.SELLER):
        stopped = await _stop_selling(db, target_id)
        open_orders = (await db.execute(select(func.count()).select_from(Order).where(
            Order.seller_id == target_id, Order.status.in_(_UNSHIPPED)))).scalar_one()

    action = "change_role" if field == "role" else ("activate" if new else "deactivate")
    details: Dict[str, Any] = {"from": getattr(old, "value", old), "to": getattr(new, "value", new),
                               **{k: v for k, v in stopped.items() if v}}
    db.add(AdminAuditLog(actor_id=actor_id, target_user_id=target_id, action=action, reason=reason, details=details))
    result = AdminActionResult(
        user=AdminUser.model_validate(user), changed=True,
        delisted_products=len(stopped.get("delisted_product_ids", ())),
        ended_flash_sales=len(stopped.get("ended_flash_sale_ids", ())),
        open_orders_as_seller=open_orders)

    await mark_user_changed(target_id)
    await db.commit()
    await invalidate_marked(db)
    await _clear_user_cache(target_id)
    logger.info("admin changed user", extra={"fields": {
        "actor_id": actor_id, "target_user_id": target_id, "action": action, "from": details["from"], "to": details["to"],
        "delisted_products": result.delisted_products, "ended_flash_sales": result.ended_flash_sales}})
    return result


async def reset_password(db: AsyncSession, actor_id: Optional[int], target_id: int, *,
                         reason: Optional[str] = None) -> AdminPasswordReset:
    """
    換成一次性的臨時密碼並登出所有裝置；原本的密碼立即失效。停用中的帳號也可以重設（先重設、再啟用）。
    明文只出現在回傳值，不寫入 log 與稽核紀錄。
    """
    password = generate_temporary_password()
    hashed = await get_password_hash_async(password)        # 在鎖定之前計算，不在 bcrypt 期間持有鎖
    user = await _lock_users(db, actor_id, target_id)
    if actor_id is not None and user.role == UserRole.ADMIN:
        raise HTTPException(status.HTTP_409_CONFLICT, "Administrator passwords can only be reset on the host")

    expires_at = datetime.now(timezone.utc) + timedelta(hours=get_settings().TEMPORARY_PASSWORD_TTL_HOURS)
    user.hashed_password = hashed
    user.temporary_password_expires_at = expires_at
    user.token_version += 1
    await db.flush()
    await db.refresh(user)
    db.add(AdminAuditLog(actor_id=actor_id, target_user_id=target_id, action="reset_password", reason=reason,
                         details={"expires_at": expires_at.isoformat()}))
    result = AdminPasswordReset(user=AdminUser.model_validate(user), temporary_password=password, expires_at=expires_at)

    await mark_user_changed(target_id)
    await db.commit()
    await _clear_user_cache(target_id)
    logger.info("admin reset password", extra={"fields": {"actor_id": actor_id, "target_user_id": target_id}})
    return result
