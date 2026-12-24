from typing import List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_read_db, get_write_db
from app.dependencies.auth import require_admin
from app.models.admin_audit import AdminAuditLog
from app.models.user import User as UserModel, UserRole
from app.routing import CommitBeforeResponseRoute
from app.schemas.admin import (
    AdminActionResult, AdminAuditEntry, AdminPasswordReset, AdminReason, AdminRoleChange, AdminUser, AdminUserPage,
)
from app.schemas.user import User
from app.services.admin_users import change_user, reset_password

router = APIRouter(prefix="/admin/users", tags=["管理員"], route_class=CommitBeforeResponseRoute,
                   dependencies=[Depends(require_admin)])

_MAX_ID = 2**31 - 1
UserId = Path(ge=1, le=_MAX_ID)
_CHANGE_RESPONSES = {
    403: {"description": "不是管理員"},
    404: {"description": "使用者不存在"},
    409: {"description": "不能變更自己的帳號"},
    503: {"description": "無法保證立即生效，沒有做任何變更，請重試"},
}


@router.get("", response_model=AdminUserPage)
async def list_users(
    email: Optional[str] = Query(None, max_length=255, description="完全相符"),
    username: Optional[str] = Query(None, max_length=100, description="完全相符"),
    role: Optional[UserRole] = None,
    is_active: Optional[bool] = None,
    before_id: Optional[int] = Query(None, ge=1, le=_MAX_ID),
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_read_db),
):
    """查詢使用者，新到舊。"""
    stmt = select(UserModel)
    for column, value in ((UserModel.email, email), (UserModel.username, username),
                          (UserModel.role, role), (UserModel.is_active, is_active)):
        if value is not None:
            stmt = stmt.where(column == value)
    if before_id is not None:
        stmt = stmt.where(UserModel.id < before_id)
    rows = (await db.execute(stmt.order_by(UserModel.id.desc()).limit(limit + 1))).scalars().all()
    items = [AdminUser.model_validate(u) for u in rows[:limit]]
    return AdminUserPage(items=items, next_before_id=items[-1].id if len(rows) > limit else None)


@router.get("/{user_id}", response_model=AdminUser)
async def get_user(user_id: int = UserId, db: AsyncSession = Depends(get_read_db)):
    user = await db.get(UserModel, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    return user


@router.get("/{user_id}/audit-logs", response_model=List[AdminAuditEntry])
async def get_audit_logs(
    user_id: int = UserId,
    before_id: Optional[int] = Query(None, ge=1, le=_MAX_ID),
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_read_db),
):
    """這個帳號被管理員變更過的紀錄，新到舊。"""
    stmt = select(AdminAuditLog).where(AdminAuditLog.target_user_id == user_id)
    if before_id is not None:
        stmt = stmt.where(AdminAuditLog.id < before_id)
    return (await db.execute(stmt.order_by(AdminAuditLog.id.desc()).limit(limit))).scalars().all()


@router.post("/{user_id}/deactivate", response_model=AdminActionResult, responses=_CHANGE_RESPONSES)
async def deactivate_user(
    user_id: int = UserId,
    body: Optional[AdminReason] = Body(None),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_write_db),
):
    """
    停用帳號，立即生效：已登入的裝置、refresh token 與重新登入都會被拒絕。
    賣家的商品會一併下架、未結束的秒殺提前結束；既有訂單不受影響，由管理員處理。
    """
    return await change_user(db, admin.id, user_id, is_active=False, reason=body.reason if body else None)


@router.post("/{user_id}/activate", response_model=AdminActionResult, responses=_CHANGE_RESPONSES)
async def activate_user(
    user_id: int = UserId,
    body: Optional[AdminReason] = Body(None),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_write_db),
):
    """重新啟用帳號。停用時下架的商品不會自動上架；停用前發出的 token 不會恢復，使用者需重新登入。"""
    return await change_user(db, admin.id, user_id, is_active=True, reason=body.reason if body else None)


@router.put("/{user_id}/role", response_model=AdminActionResult, responses=_CHANGE_RESPONSES)
async def change_role(
    body: AdminRoleChange,
    user_id: int = UserId,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_write_db),
):
    """調整角色，立即生效。改成非賣家時，商品一併下架、未結束的秒殺提前結束。"""
    return await change_user(db, admin.id, user_id, role=body.role, reason=body.reason)


@router.post("/{user_id}/reset-password", response_model=AdminPasswordReset,
             responses={**_CHANGE_RESPONSES, 409: {"description": "管理員帳號（包括自己）不能由 API 重設"}})
async def reset_user_password(
    response: Response,
    user_id: int = UserId,
    body: Optional[AdminReason] = Body(None),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_write_db),
):
    """
    重設密碼：回傳一次性的臨時密碼，並立即登出所有裝置，原本的密碼失效。
    臨時密碼不能登入，使用者必須在期限內以 POST /auth/temporary-password/exchange 換成新密碼。
    """
    response.headers["Cache-Control"] = "no-store"
    return await reset_password(db, admin.id, user_id, reason=body.reason if body else None)
