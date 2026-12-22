from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession
from app.dependencies.auth import get_current_user
from app.routing import CommitBeforeResponseRoute
from app.database import get_write_db, get_read_db
from app.repositories.cart import cart_repo
from app.schemas.cart import Cart, CartItem, CartItemCreate, CartItemUpdate
from app.schemas.user import User
from app.services.cart import cart_service

router = APIRouter(prefix="/cart", tags=["購物車"], route_class=CommitBeforeResponseRoute)


@router.get("/", response_model=Cart)
async def get_cart(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_read_db)
):
    """取得購物車內容"""
    cart = await cart_service.get_user_cart(db, current_user.id)
    # 直接以 pydantic 序列化成 JSON 回傳（輸出與 response_model 相同，Decimal 一樣是字串）。
    # 回傳 Response 時 FastAPI 不再做「轉 dict → 依 response_model 重新驗證 → jsonable_encoder → json.dumps」：
    # 42 項的購物車這段要 1.47 ms CPU（報告 §7.28）。response_model 仍保留給 OpenAPI 文件。
    return Response(content=cart.model_dump_json(), media_type="application/json")


@router.post("/items", response_model=CartItem)
async def add_to_cart(
    item_in: CartItemCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_write_db)
):
    """添加商品到購物車"""
    item = await cart_service.add_to_cart(db, current_user.id, item_in.product_id, item_in.quantity)
    # 與 GET /cart/ 相同：直接序列化回傳，略過 FastAPI 的回應驗證 + jsonable_encoder（輸出相同）
    return Response(content=item.model_dump_json(), media_type="application/json")


@router.put("/items/{product_id}", response_model=CartItem)
async def update_cart_item(
    product_id: int,
    item_in: CartItemUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_write_db)
):
    """更新購物車項目數量（檢查商品是否上架、數量是否超過庫存）"""
    item = await cart_service.update_quantity(db, current_user.id, product_id, item_in.quantity)
    return Response(content=item.model_dump_json(), media_type="application/json")


@router.delete("/items/{product_id}")
async def remove_from_cart(
    product_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_write_db)
):
    """從購物車移除商品"""
    cart_item = await cart_repo.get_cart_item(db, current_user.id, product_id)
    
    if not cart_item:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Cart item not found"
        )
    
    await db.delete(cart_item)
    await db.flush()
    
    return {"message": "Item removed from cart"}


@router.delete("/")
async def clear_cart(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_write_db)
):
    """清空購物車"""
    await cart_repo.clear_cart(db, current_user.id)
    return {"message": "Cart cleared"}
