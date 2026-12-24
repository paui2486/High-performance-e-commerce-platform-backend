import logging
from typing import Optional
from fastapi import APIRouter, Body, Depends, HTTPException, status, Form
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_write_db, get_read_db
from app.dependencies.auth import (
    bearer,
    consume_token,
    decode_and_check_type,
    get_current_user,
    load_user,
    revoke_tokens,
    token_version,
)
from app import ratelimit
from app.repositories.user import user_repo
from app.routing import CommitBeforeResponseRoute
from app.schemas.user import AuthUser, PasswordChange, TemporaryPasswordExchange, Token, User, UserCreate
from app.services.account import (
    change_password, exchange_temporary_password, issue_tokens, logout_all, temporary_password_error,
)
from app.utils.security import (
    verify_password_async,
    verify_dummy_password_async,
    get_password_hash_async,
    needs_rehash,
)
from sqlalchemy import update
from app.database import SessionLocal
from app.models.user import User as UserModel
from app.observability.metrics import PASSWORD_REHASHED

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["認證"], route_class=CommitBeforeResponseRoute)


class LogoutRequest(BaseModel):
    refresh_token: Optional[str] = None


@router.post("/register", response_model=User, dependencies=[ratelimit.limit_per_ip(ratelimit.REGISTER_PER_IP)])
async def register(
    user_in: UserCreate,
    db: AsyncSession = Depends(get_write_db)
):
    """使用者註冊"""
    existing_user = await user_repo.get_by_email(db, email=user_in.email)
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered"
        )
    
    existing_username = await user_repo.get_by_username(db, username=user_in.username)
    if existing_username:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Username already taken"
        )
    
    # 結束唯讀交易、把 DB 連線還回 pool，避免在約 240 ms 的 bcrypt 運算期間佔住連線
    await db.rollback()

    user_data = user_in.model_dump(exclude={"password"})
    user_data["hashed_password"] = await get_password_hash_async(user_in.password)

    try:
        user = await user_repo.create(db, obj_in=user_data)
    except IntegrityError:
        # 檢查與寫入之間被另一個請求搶先註冊，交給 unique constraint 把關
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email or username already registered"
        )
    # commit 由 CommitBeforeResponseRoute 在回應送出前執行
    return user


async def _rehash_password(user_id: int, password: str, old_hash: str) -> None:
    """
    BCRYPT_ROUNDS 調整後，登入成功時以新的 cost 重新雜湊（只有這時拿得到明文密碼）。
    只在雜湊仍是剛才驗證的那一個時寫入：否則會把同時間剛改好的新密碼蓋回舊密碼。
    失敗只記錄：舊雜湊仍然有效，下次登入再試，不影響這次登入。
    """
    try:
        new_hash = await get_password_hash_async(password)
        async with SessionLocal() as db:
            result = await db.execute(
                update(UserModel)
                .where(UserModel.id == user_id, UserModel.hashed_password == old_hash)
                .values(hashed_password=new_hash)
                .execution_options(synchronize_session=False))
            await db.commit()
        if result.rowcount:
            PASSWORD_REHASHED.inc()
    except Exception:
        logger.warning("Password rehash failed; keeping the old hash", exc_info=True)


@router.post("/login", response_model=Token, dependencies=[ratelimit.limit_per_ip(ratelimit.LOGIN_PER_IP)])
async def login(
    username: str = Form(...),
    password: str = Form(...),
    db: AsyncSession = Depends(get_read_db)
):
    """
    使用者登入。
    限流：同一 IP 每分鐘 20 次（nginx 另有更寬的 per-IP 上限）；
    同一帳號 15 分鐘內失敗 5 次即暫停登入，直到視窗結束（不論來源 IP）。
    """
    # 失敗次數已達上限：直接 429，不查 DB、不做 bcrypt
    await ratelimit.check_login_allowed(username)
    try:
        # 查找使用者
        user = await user_repo.get_by_username(db, username=username)
        
        if not user:
            await db.rollback()
            # 與「密碼錯誤」花一樣的時間，避免以回應時間探測帳號是否存在
            await verify_dummy_password_async(password)
            await ratelimit.record_login_failure(username)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect username or password",
                headers={"WWW-Authenticate": "Bearer"},
            )
        
        # 先取出需要的欄位，再結束交易把 DB 連線還回 pool
        # （rollback 會 expire ORM 物件，之後不能再讀 user 的屬性）
        user_id = user.id
        hashed_password = user.hashed_password
        is_active = user.is_active
        # 與密碼雜湊同一次讀取：驗證期間密碼被改掉的話，這裡發出的 token 版本已過期、不能使用
        version = user.token_version
        temporary_expires_at = user.temporary_password_expires_at
        await db.rollback()

        # 驗證密碼（在 threadpool 執行，不阻塞 event loop）
        if not await verify_password_async(password, hashed_password):
            await ratelimit.record_login_failure(username)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Incorrect username or password",
                headers={"WWW-Authenticate": "Bearer"},
            )
        
        # 檢查使用者狀態
        if not is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Inactive user"
            )
        
        await ratelimit.clear_login_failures(username)

        if temporary_expires_at is not None:
            raise temporary_password_error(temporary_expires_at)

        if needs_rehash(hashed_password):
            await _rehash_password(user_id, password, hashed_password)

        return issue_tokens(user_id, version)
    
    except HTTPException:
        raise
    except Exception:
        # 不把例外訊息回給 client（可能含 SQL、內部主機名稱）；完整堆疊寫進 log，以 request_id 對照
        logger.exception("Login failed with unexpected error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error"
        )


@router.post("/refresh", response_model=Token, dependencies=[ratelimit.limit_per_ip(ratelimit.REFRESH_PER_IP)])
async def refresh_token(
    credentials: HTTPAuthorizationCredentials = Depends(bearer),
):
    """
    刷新 access token（refresh token 輪替）。
    舊的 refresh token 以 SET NX 原子地列入黑名單：被竊取的 refresh token 只能用一次，
    同一個 token 並發送出兩次也只有一個請求換得到新 token。
    """
    token = credentials.credentials
    try:
        payload = decode_and_check_type(token, "refresh")
    except HTTPException:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    if not await consume_token(payload, token):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    user = await load_user(payload["sub"], fresh=True)   # 發新 token 前以 DB 為準，不用快取
    if not user or not user.is_active or token_version(payload) != user.token_version:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    return issue_tokens(user.id, user.token_version)


@router.post("/logout")
async def logout(
    body: Optional[LogoutRequest] = Body(default=None),
    credentials: HTTPAuthorizationCredentials = Depends(bearer),
):
    """
    使用者登出：把目前的 access token 列入黑名單；
    若 body 帶 refresh_token，一併註銷，避免登出後仍可換發新 token。
    """
    access_token = credentials.credentials
    access_payload = decode_and_check_type(access_token, "access")
    tokens = [(access_payload, access_token)]

    if body and body.refresh_token:
        try:
            refresh_payload = decode_and_check_type(body.refresh_token, "refresh")
        except HTTPException:
            refresh_payload = None  # 無效或過期的 refresh token 本來就不能用，忽略即可
        if refresh_payload and refresh_payload["sub"] == access_payload["sub"]:
            tokens.append((refresh_payload, body.refresh_token))

    await revoke_tokens(tokens)   # access + refresh token 一次 Redis 來回寫入黑名單

    return {"message": "Successfully logged out"}


@router.put(
    "/password", response_model=Token,
    dependencies=[ratelimit.limit_per_user(ratelimit.PASSWORD_CHANGE_PER_USER)],
    responses={
        400: {"description": "目前的密碼錯誤，或新舊密碼相同"},
        409: {"description": "密碼同時被另一個請求修改"},
        503: {"description": "無法保證立即生效，密碼沒有變更，請重試"},
    },
)
async def update_password(
    body: PasswordChange,
    current_user: AuthUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_write_db),
):
    """
    修改密碼，並立即登出所有裝置。
    回應是給目前裝置使用的新 token；原本的 access / refresh token 也已失效，client 必須換上新的。
    """
    return await change_password(db, current_user.id, body.current_password, body.new_password)


@router.post(
    "/temporary-password/exchange", response_model=Token,
    dependencies=[ratelimit.limit_per_ip(ratelimit.LOGIN_PER_IP)],
    responses={
        400: {"description": "帳號已停用，或新密碼與臨時密碼相同"},
        401: {"description": "帳號或臨時密碼錯誤，或臨時密碼已使用過"},
        403: {"description": "臨時密碼已過期"},
        409: {"description": "密碼同時被另一個請求修改"},
        503: {"description": "無法保證立即生效，密碼沒有變更，請重試"},
    },
)
async def exchange_temporary(body: TemporaryPasswordExchange, db: AsyncSession = Depends(get_write_db)):
    """以管理員重設的臨時密碼設定新密碼，並直接登入。臨時密碼只能使用一次。"""
    tokens = await exchange_temporary_password(db, body.username, body.temporary_password, body.new_password)
    await ratelimit.clear_login_failures(body.username)
    return tokens


@router.post("/logout-all", responses={503: {"description": "無法保證立即生效，沒有登出任何裝置，請重試"}})
async def logout_all_devices(
    current_user: AuthUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_write_db),
):
    """立即登出所有裝置（包括目前這一台），之後需重新登入。"""
    await logout_all(db, current_user.id)
    return {"message": "Successfully logged out from all devices"}


@router.get("/me", response_model=User)
async def get_current_user_info(current_user: User = Depends(get_current_user)):
    """取得當前使用者資訊"""
    return current_user
