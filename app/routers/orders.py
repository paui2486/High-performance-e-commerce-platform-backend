from typing import List, Optional
from fastapi import APIRouter, Depends, Header, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession
from app import ratelimit
from app.dependencies.auth import get_current_user, require_seller, require_seller_or_admin
from app.routing import CommitBeforeResponseRoute
from app.database import get_write_db, get_read_db
from app.repositories.order import order_repo
from app.schemas.order import Checkout, Order, OrderCreate, OrderStatusUpdate
from app.schemas.user import User
from app.services.order import order_service

router = APIRouter(prefix="/orders", tags=["訂單"], route_class=CommitBeforeResponseRoute)


@router.post("/", response_model=Checkout, dependencies=[ratelimit.limit_per_user(ratelimit.ORDER_CREATE_PER_USER)])
async def create_order(
    order_in: OrderCreate,
    idempotency_key: Optional[str] = Header(
        default=None, alias="Idempotency-Key", min_length=1, max_length=64,
        pattern=r"^[A-Za-z0-9._:-]+$",
        description="建議每次結帳產生一個 UUID；重送同一個 key 會回傳同一筆訂單，不會重複下單",
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_write_db)
):
    """
    從購物車結帳。購物車含多個賣家的商品時，依賣家拆成多筆訂單（`orders`，每筆只屬於一個賣家），
    回傳整筆結帳（checkout）。付款以 checkout 為單位一次完成；出貨、取消、退款以訂單為單位。
    """
    checkout, replayed = await order_service.place_order(db, current_user.id, order_in, idempotency_key)
    # 直接回傳序列化好的 JSON，略過 FastAPI 的回應驗證 + jsonable_encoder（輸出與 response_model 相同）。
    # 新建立的已是 Checkout schema（model_validate 原樣回傳）；重送查到的是 ORM 物件，在這裡轉換。
    body = Checkout.model_validate(checkout).model_dump_json()
    headers = {"Idempotent-Replayed": "true"} if replayed else None
    return Response(body, media_type="application/json", headers=headers)


@router.get("/", response_model=List[Order])
async def get_my_orders(
    skip: int = 0,
    limit: int = Query(default=20, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_read_db)
):
    """取得我的訂單列表"""
    return await order_repo.get_user_orders(db, current_user.id, skip, limit)


@router.get("/sold", response_model=List[Order])
async def get_seller_orders(
    skip: int = Query(default=0, ge=0, le=10000),
    limit: int = Query(default=20, ge=1, le=100),
    current_user: User = Depends(require_seller),
    db: AsyncSession = Depends(get_read_db)
):
    """賣家：自己的訂單（結帳時已依賣家拆單，每筆訂單只屬於一個賣家），新到舊。"""
    return await order_repo.get_seller_orders(db, current_user.id, skip, limit)


@router.get("/checkouts/{checkout_id}", response_model=Checkout)
async def get_checkout(
    checkout_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_read_db)
):
    """買家：一次結帳拆成的所有訂單"""
    return await order_service.get_checkout_for_buyer(db, checkout_id, current_user.id)


@router.post("/checkouts/{checkout_id}/pay", response_model=Checkout,
             dependencies=[ratelimit.limit_per_user(ratelimit.ORDER_PAY_PER_USER)])
async def pay_checkout(
    checkout_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_write_db)
):
    """模擬付款：一次付清整筆結帳（已被買家取消的賣家訂單不收款）"""
    return await order_service.pay_checkout(db, checkout_id, current_user.id)


@router.get("/{order_id}", response_model=Order)
async def get_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_read_db)
):
    """取得訂單詳情（買家：自己的訂單；賣家：自己的訂單；管理員：全部）"""
    return await order_service.get_order_for_user(db, order_id, current_user)


@router.post("/{order_id}/pay", response_model=Order, dependencies=[ratelimit.limit_per_user(ratelimit.ORDER_PAY_PER_USER)])
async def pay_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_write_db)
):
    """模擬付款：一次付清這筆訂單所屬結帳中所有待付款的訂單（買家只付一次錢）"""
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
