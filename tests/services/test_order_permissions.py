"""訂單權限與狀態機（修正：任何賣家可讀寫任何訂單、可任意改付款狀態、取消不歸還庫存）。"""
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.models.order import OrderStatus, PaymentStatus
from app.models.user import UserRole
from app.schemas.order import OrderStatusUpdate
from app.schemas.user import User
from app.services.order import OrderService, can_view_order

BUYER, OTHER_BUYER, SELLER, OTHER_SELLER, ADMIN = 1, 2, 10, 11, 99


def user(uid, role):
    return User(id=uid, email=f"u{uid}@example.com", username=f"u{uid}", role=role,
                is_active=True, is_verified=False)


def order(status=OrderStatus.PAID, payment=PaymentStatus.COMPLETED, sellers=(SELLER,)):
    items = [SimpleNamespace(product_id=100 + i, quantity=2, product=SimpleNamespace(seller_id=s))
             for i, s in enumerate(sellers)]
    # 拆單後每筆訂單只屬於一個賣家（seller_id）；跨賣家只會出現在拆單上線前的舊訂單（seller_id = None）
    seller_id = sellers[0] if len(set(sellers)) == 1 else None
    return SimpleNamespace(id=1, buyer_id=BUYER, status=status, payment_status=payment, seller_id=seller_id,
                           total_amount=Decimal("10"), order_items=items)


@pytest.fixture
def db():
    return AsyncMock()


# ---------------------------------------------------------------- 讀取權限

@pytest.mark.parametrize("viewer,expected", [
    (user(BUYER, UserRole.BUYER), True),
    (user(OTHER_BUYER, UserRole.BUYER), False),
    (user(SELLER, UserRole.SELLER), True),
    (user(OTHER_SELLER, UserRole.SELLER), False),   # 漏洞 V3：過去任何賣家都能看
    (user(ADMIN, UserRole.ADMIN), True),
])
def test_can_view_order(viewer, expected):
    assert can_view_order(order(), viewer) is expected


@pytest.mark.asyncio
async def test_unauthorized_view_returns_404_not_403(db):
    """不可區分「不存在」與「無權限」，避免以 id 探測訂單。"""
    with patch("app.repositories.order.order_repo.get_order_with_items", return_value=order()):
        with pytest.raises(HTTPException) as exc:
            await OrderService.get_order_for_user(db, 1, user(OTHER_BUYER, UserRole.BUYER))
    assert exc.value.status_code == 404


# ---------------------------------------------------------------- 修改權限

@pytest.mark.asyncio
async def test_unrelated_seller_cannot_update(db):
    """漏洞 V1：過去任何賣家都能修改任何訂單。"""
    with patch("app.repositories.order.order_repo.get_order_with_items", return_value=order()), \
         patch("app.repositories.order.order_repo.compare_and_set_status", new_callable=AsyncMock) as cas:
        with pytest.raises(HTTPException) as exc:
            await OrderService.update_status_by_staff(db, 1, user(OTHER_SELLER, UserRole.SELLER), OrderStatus.SHIPPED)
    assert exc.value.status_code == 404
    cas.assert_not_called()


def test_seller_visibility_uses_order_seller_id():
    """拆單後以 orders.seller_id 判斷：同一筆 checkout 的其他賣家看不到這筆訂單。"""
    o = order(sellers=(SELLER,))
    o.order_items[0].product.seller_id = OTHER_SELLER   # 即使明細資料不一致，也以訂單的 seller_id 為準
    assert can_view_order(o, user(SELLER, UserRole.SELLER)) is True
    assert can_view_order(o, user(OTHER_SELLER, UserRole.SELLER)) is False


def test_legacy_mixed_order_visible_to_each_involved_seller():
    o = order(sellers=(SELLER, OTHER_SELLER))
    assert can_view_order(o, user(SELLER, UserRole.SELLER)) is True
    assert can_view_order(o, user(OTHER_SELLER, UserRole.SELLER)) is True
    assert can_view_order(o, user(12, UserRole.SELLER)) is False


@pytest.mark.asyncio
async def test_seller_cannot_update_legacy_mixed_seller_order(db):
    with patch("app.repositories.order.order_repo.get_order_with_items",
               return_value=order(sellers=(SELLER, OTHER_SELLER))), \
         patch("app.repositories.order.order_repo.compare_and_set_status", new_callable=AsyncMock) as cas:
        with pytest.raises(HTTPException) as exc:
            await OrderService.update_status_by_staff(db, 1, user(SELLER, UserRole.SELLER), OrderStatus.PROCESSING)
    assert exc.value.status_code == 403
    cas.assert_not_called()


@pytest.mark.asyncio
async def test_admin_can_update_legacy_mixed_seller_order(db):
    o = order(sellers=(SELLER, OTHER_SELLER))
    with patch("app.repositories.order.order_repo.get_order_with_items", return_value=o), \
         patch("app.repositories.order.order_repo.compare_and_set_status", new_callable=AsyncMock, return_value=True):
        await OrderService.update_status_by_staff(db, 1, user(ADMIN, UserRole.ADMIN), OrderStatus.PROCESSING)


# ---------------------------------------------------------------- 狀態機

@pytest.mark.parametrize("current,new,allowed", [
    (OrderStatus.PAID, OrderStatus.PROCESSING, True),
    (OrderStatus.PROCESSING, OrderStatus.SHIPPED, True),
    (OrderStatus.SHIPPED, OrderStatus.DELIVERED, True),
    (OrderStatus.PENDING, OrderStatus.CANCELLED, True),
    (OrderStatus.PENDING, OrderStatus.PAID, False),        # 付款只能走 /pay
    (OrderStatus.PENDING, OrderStatus.DELIVERED, False),   # 漏洞 V2：未付款直接送達
    (OrderStatus.DELIVERED, OrderStatus.CANCELLED, False), # 終止狀態不可再變
    (OrderStatus.CANCELLED, OrderStatus.PAID, False),
    (OrderStatus.SHIPPED, OrderStatus.CANCELLED, False),
])
@pytest.mark.asyncio
async def test_status_transitions(db, current, new, allowed):
    with patch("app.repositories.order.order_repo.get_order_with_items", return_value=order(status=current)), \
         patch("app.repositories.order.order_repo.compare_and_set_status", new_callable=AsyncMock, return_value=True) as cas, \
         patch("app.repositories.product.product_repo.increase_stock", new_callable=AsyncMock):
        if allowed:
            await OrderService.update_status_by_staff(db, 1, user(SELLER, UserRole.SELLER), new)
            assert cas.await_args.kwargs["expected_status"] == current
        else:
            with pytest.raises(HTTPException) as exc:
                await OrderService.update_status_by_staff(db, 1, user(SELLER, UserRole.SELLER), new)
            assert exc.value.status_code == 409
            cas.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_paid_order_refunds_and_restocks(db):
    """漏洞 V5：過去取消訂單不會歸還庫存。"""
    o = order(status=OrderStatus.PAID, payment=PaymentStatus.COMPLETED, sellers=(SELLER, SELLER))
    with patch("app.repositories.order.order_repo.get_order_with_items", return_value=o), \
         patch("app.repositories.order.order_repo.compare_and_set_status", new_callable=AsyncMock, return_value=True) as cas, \
         patch("app.repositories.product.product_repo.increase_stock", new_callable=AsyncMock) as restock:
        await OrderService.update_status_by_staff(db, 1, user(SELLER, UserRole.SELLER), OrderStatus.CANCELLED)
    assert cas.await_args.kwargs["new_payment_status"] == PaymentStatus.REFUNDED
    assert restock.await_args_list == [call(db, 100, 2), call(db, 101, 2)]


@pytest.mark.asyncio
async def test_cancel_unpaid_order_does_not_refund(db):
    o = order(status=OrderStatus.PENDING, payment=PaymentStatus.PENDING)
    with patch("app.repositories.order.order_repo.get_order_with_items", return_value=o), \
         patch("app.repositories.order.order_repo.compare_and_set_status", new_callable=AsyncMock, return_value=True) as cas, \
         patch("app.repositories.product.product_repo.increase_stock", new_callable=AsyncMock):
        await OrderService.update_status_by_staff(db, 1, user(SELLER, UserRole.SELLER), OrderStatus.CANCELLED)
    assert cas.await_args.kwargs["new_payment_status"] is None


@pytest.mark.asyncio
async def test_concurrent_modification_returns_409_and_no_restock(db):
    """例如買家剛好同時付款：CAS 失敗，不可歸還庫存。"""
    with patch("app.repositories.order.order_repo.get_order_with_items",
               return_value=order(status=OrderStatus.PENDING, payment=PaymentStatus.PENDING)), \
         patch("app.repositories.order.order_repo.compare_and_set_status", new_callable=AsyncMock, return_value=False), \
         patch("app.repositories.product.product_repo.increase_stock", new_callable=AsyncMock) as restock:
        with pytest.raises(HTTPException) as exc:
            await OrderService.update_status_by_staff(db, 1, user(SELLER, UserRole.SELLER), OrderStatus.CANCELLED)
    assert exc.value.status_code == 409
    restock.assert_not_called()


# ---------------------------------------------------------------- 輸入欄位

@pytest.mark.parametrize("payload", [
    {"status": "delivered", "payment_status": "completed"},
    {"status": "shipped", "notes": "hacked"},
    {},
])
def test_status_update_schema_rejects_other_fields(payload):
    with pytest.raises(ValidationError):
        OrderStatusUpdate(**payload)
