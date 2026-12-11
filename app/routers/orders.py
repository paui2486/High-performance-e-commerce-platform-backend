from typing import List
from fastapi import APIRouter, Depends, HTTPException, status, Query
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_write_db, get_read_db
from app.repositories.order import order_repo
from app.repositories.user import user_repo
from app.schemas.order import Order, OrderCreate, OrderUpdate
from app.schemas.user import User
from app.services.order import order_service
from app.utils.security import decode_token
from app.models.user import UserRole

router = APIRouter(prefix="/orders", tags=["訂單"])
security = HTTPBearer()


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_read_db)
) -> User:
    """取得當前使用者"""
    token = credentials.credentials
    payload = decode_token(token)
    
    if payload is None or payload.get("type") != "access":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials"
        )
    
    user_id = payload.get("sub")
    user = await user_repo.get(db, id=user_id)
    
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials"
        )
    
    return user


async def require_seller(current_user: User = Depends(get_current_user)) -> User:
    """要求賣家角色"""
    if current_user.role != UserRole.SELLER:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions"
        )
    return current_user


@router.post("/", response_model=Order)
async def create_order(
    order_in: OrderCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_write_db)
):
    """從購物車建立訂單"""
    order = await order_service.create_order_from_cart(db, current_user.id, order_in)
    # FastAPI 0.104 的 yield dependency（get_db 的 commit）在回應送出「之後」才執行：
    # 先明確 commit，確保 client 收到 200 時資料已持久化（commit 失敗則回 500 而非假成功）
    await db.commit()
    return order


@router.get("/", response_model=List[Order])
async def get_my_orders(
    skip: int = 0,
    limit: int = Query(default=20, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_read_db)
):
    """取得我的訂單列表"""
    return await order_repo.get_user_orders(db, current_user.id, skip, limit)


@router.get("/{order_id}", response_model=Order)
async def get_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_read_db)
):
    """取得訂單詳情"""
    order = await order_repo.get_order_with_items(db, order_id)
    
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )
    
    if current_user.role == UserRole.BUYER and order.buyer_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not enough permissions"
        )
    
    return order


@router.post("/{order_id}/pay", response_model=Order)
async def pay_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_write_db)
):
    """模擬訂單付款"""
    order = await order_service.simulate_payment(db, order_id, current_user.id)
    await db.commit()  # 理由同 create_order
    return order


@router.put("/{order_id}", response_model=Order)
async def update_order_status(
    order_id: int,
    order_in: OrderUpdate,
    current_user: User = Depends(require_seller),
    db: AsyncSession = Depends(get_write_db)
):
    """賣家更新訂單狀態"""
    order = await order_repo.get_order_with_items(db, order_id)
    
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )
    
    update_data = order_in.model_dump(exclude_unset=True)
    updated_order = await order_repo.update(db, db_obj=order, obj_in=update_data)
    
    return await order_repo.get_order_with_items(db, updated_order.id)
