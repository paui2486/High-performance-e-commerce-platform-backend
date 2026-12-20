from fastapi import APIRouter, Depends, Path, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_read_db, get_write_db
from app.dependencies.auth import get_current_user, require_seller_or_admin
from app.routing import CommitBeforeResponseRoute
from app.schemas.flash_sale import (
    FlashPurchase, FlashSale, FlashSaleCreate, FlashSaleStatus, FlashSubscription, Reservation,
)
from app.schemas.user import User
from app.services.flash_sale import flash_sale_service

router = APIRouter(prefix="/flash-sales", tags=["秒殺"], route_class=CommitBeforeResponseRoute)

SaleId = Path(ge=1, le=2**31 - 1)


@router.post("/", response_model=FlashSale)
async def create_flash_sale(
    data: FlashSaleCreate,
    current_user: User = Depends(require_seller_or_admin),
    db: AsyncSession = Depends(get_write_db),
):
    """賣家（自己的商品）或管理員建立秒殺活動。quota 件會立即從商品庫存預留，活動結束後沒賣出的自動還回。"""
    return await flash_sale_service.create_sale(db, current_user, data)


# 必須在 /{sale_id} 之前註冊
@router.get("/reservations/{reservation_id}", response_model=Reservation,
            responses={404: {"description": "不存在、已過期或不是自己的"}})
async def get_reservation(
    reservation_id: str = Path(pattern=r"^[0-9a-f]{32}$"),
    current_user: User = Depends(get_current_user),
):
    """搶購結果。pending 時請稍後再查（建議間隔 0.5–1 秒）；confirmed 後以 checkout_id 付款。"""
    return await flash_sale_service.get_reservation(reservation_id, current_user.id)


@router.get("/{sale_id}", response_model=FlashSaleStatus)
async def get_flash_sale(sale_id: int = SaleId, db: AsyncSession = Depends(get_read_db)):
    """活動資訊與目前剩餘名額（不需登入）。"""
    return await flash_sale_service.get_sale_status(db, sale_id)


@router.post("/{sale_id}/subscribe", response_model=FlashSubscription,
             responses={404: {"description": "活動不存在"}, 410: {"description": "活動已結束"}})
async def subscribe(
    sale_id: int = SaleId,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_read_db),
):
    """
    登記關注（開賣提醒）。重複登記沒有副作用。
    登記的買家會在開賣前預先載入快取，開賣瞬間搶購不必等 DB 查使用者資料。
    """
    return await flash_sale_service.subscribe(db, sale_id, current_user)


@router.post(
    "/{sale_id}/purchase", response_model=Reservation, status_code=status.HTTP_202_ACCEPTED,
    responses={
        404: {"description": "活動不存在"},
        409: {"description": "已搶過（每人限購一件），或活動尚未開始"},
        410: {"description": "已售完，或活動已結束"},
        503: {"description": "暫時無法處理，請稍後重試"},
    },
)
async def purchase(
    body: FlashPurchase,
    response: Response,
    sale_id: int = SaleId,
    current_user: User = Depends(get_current_user),
):
    """
    搶購（每人每場限購一件）。202 代表已取得名額，訂單於數百毫秒內建立：
    以 GET /flash-sales/reservations/{reservation_id} 查詢結果，confirmed 後於付款期限內付款。
    """
    rid = await flash_sale_service.purchase(sale_id, current_user.id, body)
    response.headers["Location"] = f"/api/v1/flash-sales/reservations/{rid}"
    return Reservation(reservation_id=rid, status="pending")
