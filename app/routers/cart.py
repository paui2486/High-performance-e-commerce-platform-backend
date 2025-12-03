from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_write_db, get_read_db
from app.repositories.cart import cart_repo
from app.repositories.user import user_repo
from app.schemas.cart import Cart, CartItem, CartItemCreate, CartItemUpdate
from app.schemas.user import User
from app.services.cart import cart_service
from app.utils.security import decode_token

router = APIRouter(prefix="/cart", tags=["購物車"])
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


@router.get("/", response_model=Cart)
async def get_cart(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_read_db)
):
    """取得購物車內容"""
    return await cart_service.get_user_cart(db, current_user.id)


@router.post("/items", response_model=CartItem)
async def add_to_cart(
    item_in: CartItemCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_write_db)
):
    """添加商品到購物車"""
    return await cart_service.add_to_cart(
        db, current_user.id, item_in.product_id, item_in.quantity
    )


@router.put("/items/{product_id}", response_model=CartItem)
async def update_cart_item(
    product_id: int,
    item_in: CartItemUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_write_db)
):
    """更新購物車項目數量"""
    cart_item = await cart_repo.get_cart_item(db, current_user.id, product_id)
    
    if not cart_item:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Cart item not found"
        )
    
    cart_item.quantity = item_in.quantity
    await db.flush()
    await db.refresh(cart_item, ["product"])
    
    subtotal = cart_item.product.price * cart_item.quantity
    
    return CartItem(
        id=cart_item.id,
        user_id=cart_item.user_id,
        product_id=cart_item.product_id,
        quantity=cart_item.quantity,
        product=cart_item.product,
        subtotal=subtotal
    )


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
