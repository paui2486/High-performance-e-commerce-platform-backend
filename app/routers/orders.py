from typing import List, Optional
from fastapi import APIRouter, Depends, Header, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession
from app import ratelimit
from app.dependencies.auth import get_current_user, require_seller_or_admin
from app.routing import CommitBeforeResponseRoute
from app.database import get_write_db, get_read_db
from app.repositories.order import order_repo
from app.schemas.order import Order, OrderCreate, OrderStatusUpdate
from app.schemas.user import User
from app.services.order import order_service

router = APIRouter(prefix="/orders", tags=["訂單"], route_class=CommitBeforeResponseRoute)


@router.post("/", response_model=Order, dependencies=[ratelimit.limit_per_user(ratelimit.ORDER_CREATE_PER_USER)])
async def create_order(
    order_in: OrderCreate,
    response: Response,
    idempotency_key: Optional[str] = Header(
        default=None, alias="Idempotency-Key", min_length=1, max_length=64,
        pattern=r"^[A-Za-z0-9._:-]+$",
        description="建議每次結帳產生一個 UUID；重送同一個 key 會回傳同一筆訂單，不會重複下單",
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_write_db)
):
    """從購物車建立訂單"""
    order, replayed = await order_service.place_order(db, current_user.id, order_in, idempotency_key)
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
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
    """取得訂單詳情（買家：自己的訂單；賣家：含自己商品的訂單；管理員：全部）"""
    return await order_service.get_order_for_user(db, order_id, current_user)


@router.post("/{order_id}/pay", response_model=Order, dependencies=[ratelimit.limit_per_user(ratelimit.ORDER_PAY_PER_USER)])
async def pay_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_write_db)
):
    """模擬訂單付款"""
    return await order_service.simulate_payment(db, order_id, current_user.id)


@router.post("/{order_id}/cancel", response_model=Order)
async def cancel_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_write_db)
):
    """
    買家取消自己的訂單：待付款或已付款（尚未開始處理）可取消，已付款者標記退款；庫存立即歸還。
    """
    return await order_service.cancel_by_buyer(db, order_id, current_user.id)


@router.put("/{order_id}", response_model=Order)
async def update_order_status(
    order_id: int,
    order_in: OrderStatusUpdate,
    current_user: User = Depends(require_seller_or_admin),
    db: AsyncSession = Depends(get_write_db)
):
    """
    賣家 / 管理員更新訂單狀態。
    允許的轉換：paid → processing → shipped → delivered；pending / paid / processing → cancelled。
    """
    return await order_service.update_status_by_staff(db, order_id, current_user, order_in.status)
