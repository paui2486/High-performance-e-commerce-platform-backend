from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException, status, Form
from fastapi.security import OAuth2PasswordRequestForm, HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_write_db, get_read_db
from app.repositories.user import user_repo
from app.schemas.user import UserCreate, User, Token
from app.utils.security import (
    verify_password_async,
    get_password_hash_async,
    create_access_token, 
    create_refresh_token,
    decode_token
)
from app.config import get_settings

settings = get_settings()
router = APIRouter(prefix="/auth", tags=["認證"])
security = HTTPBearer()


@router.post("/register", response_model=User)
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
    # FastAPI 0.104 的 yield dependency（get_db 的 commit）在回應送出「之後」才執行：
    # 先明確 commit，確保 client 收到 200 時資料已持久化（commit 失敗則回 500 而非假成功）
    await db.commit()
    return user


@router.post("/login", response_model=Token)
async def login(
    username: str = Form(...),
    password: str = Form(...),
    db: AsyncSession = Depends(get_read_db)
):
    """使用者登入"""
    try:
        # 查找使用者
        user = await user_repo.get_by_username(db, username=username)
        
        if not user:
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
        await db.rollback()

        # 驗證密碼（在 threadpool 執行，不阻塞 event loop）
        if not await verify_password_async(password, hashed_password):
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
        
        # 生成 tokens
        access_token = create_access_token(subject=user_id)
        refresh_token = create_refresh_token(subject=user_id)
        
        return Token(
            access_token=access_token,
            refresh_token=refresh_token,
            token_type="bearer"
        )
    
    except HTTPException:
        raise
    except Exception as e:
        print(f"Login error: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e)
        )


@router.post("/refresh", response_model=Token)
async def refresh_token(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_read_db)
):
    """刷新 access token"""
    refresh_token = credentials.credentials
    payload = decode_token(refresh_token)
    
    if payload is None or payload.get("type") != "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token"
        )
    
    user_id = payload.get("sub")
    user = await user_repo.get(db, id=user_id)
    
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token"
        )
    
    new_access_token = create_access_token(subject=user.id)
    new_refresh_token = create_refresh_token(subject=user.id)
    
    return Token(
        access_token=new_access_token,
        refresh_token=new_refresh_token,
        token_type="bearer"
    )


@router.post("/logout")
async def logout(
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    """使用者登出"""
    return {"message": "Successfully logged out"}


@router.get("/me", response_model=User)
async def get_current_user_info(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_read_db)
):
    """取得當前使用者資訊"""
    token = credentials.credentials
    payload = decode_token(token)
    
    if payload is None or payload.get("type") != "access":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials"
        )
    
    user_id = payload.get("sub")
    user = await user_repo.get(db, id=user_id)
    
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials"
        )
    
    return user
