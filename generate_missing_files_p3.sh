#!/bin/bash

# ============================================================================
# 自動生成所有缺失的應用程式檔案 - 第三部分
# Routers (API 路由)
# ============================================================================

set -e

GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
NC='\033[0m'

echo -e "${BLUE}建立 Routers（第三部分 - 最後部分）...${NC}"
echo ""

FILE_COUNT=0

# 確認在專案根目錄
if [ ! -d "app" ]; then
    echo -e "${YELLOW}⚠️  請在專案根目錄執行此腳本${NC}"
    exit 1
fi

# ============================================================================
# 6. Routers - API 路由
# ============================================================================
echo -e "${YELLOW}🌐 建立 Routers (API 路由)...${NC}"

# app/routers/auth.py
cat > app/routers/auth.py << 'EOF'
from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_write_db, get_read_db
from app.repositories.user import user_repo
from app.schemas.user import UserCreate, User, Token
from app.utils.security import (
    verify_password, 
    get_password_hash, 
    create_access_token, 
    create_refresh_token,
    decode_token
)
from app.services.auth import auth_service, security
from app.config import get_settings

settings = get_settings()
router = APIRouter(prefix="/auth", tags=["認證"])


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
    
    user_data = user_in.model_dump(exclude={"password"})
    user_data["hashed_password"] = get_password_hash(user_in.password)
    
    user = await user_repo.create(db, obj_in=user_data)
    return user


@router.post("/login", response_model=Token)
async def login(
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: AsyncSession = Depends(get_read_db)
):
    """使用者登入"""
    user = await user_repo.get_by_username(db, username=form_data.username)
    
    if not user or not verify_password(form_data.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Inactive user"
        )
    
    access_token = create_access_token(subject=user.id)
    refresh_token = create_refresh_token(subject=user.id)
    
    return Token(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer"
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
    
    await auth_service.revoke_token(refresh_token)
    
    new_access_token = create_access_token(subject=user.id)
    new_refresh_token = create_refresh_token(subject=user.id)
    
    return Token(
        access_token=new_access_token,
        refresh_token=new_refresh_token,
        token_type="bearer"
    )


@router.post("/logout")
async def logout(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    current_user: User = Depends(auth_service.get_current_active_user)
):
    """使用者登出"""
    token = credentials.credentials
    await auth_service.revoke_token(token)
    return {"message": "Successfully logged out"}


@router.get("/me", response_model=User)
async def get_current_user_info(
    current_user: User = Depends(auth_service.get_current_active_user)
):
    """取得當前使用者資訊"""
    return current_user
EOF
echo -e "  ${GREEN}✓${NC} app/routers/auth.py"
((FILE_COUNT++))

# app/routers/products.py
cat > app/routers/products.py << 'EOF'
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_write_db, get_read_db
from app.repositories.product import product_repo
from app.schemas.product import Product, ProductCreate, ProductUpdate
from app.schemas.user import User
from app.services.auth import auth_service
from app.models.user import UserRole

router = APIRouter(prefix="/products", tags=["商品"])


@router.get("/", response_model=List[Product])
async def get_products(
    skip: int = 0,
    limit: int = Query(default=20, le=100),
    category: Optional[str] = None,
    search: Optional[str] = None,
    db: AsyncSession = Depends(get_read_db)
):
    """取得商品列表（支援分頁、分類過濾、搜尋）"""
    products = await product_repo.get_active_products(
        db, skip=skip, limit=limit, category=category, search=search
    )
    return products


@router.get("/{product_id}", response_model=Product)
async def get_product(
    product_id: int,
    db: AsyncSession = Depends(get_read_db)
):
    """取得單一商品詳情"""
    product = await product_repo.get(db, id=product_id)
    if not product or not product.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found"
        )
    return product


@router.post("/", response_model=Product)
async def create_product(
    product_in: ProductCreate,
    current_user: User = Depends(auth_service.require_role(UserRole.SELLER)),
    db: AsyncSession = Depends(get_write_db)
):
    """賣家建立商品"""
    product_data = product_in.model_dump()
    product_data["seller_id"] = current_user.id
    
    product = await product_repo.create(db, obj_in=product_data)
    return product


@router.put("/{product_id}", response_model=Product)
async def update_product(
    product_id: int,
    product_in: ProductUpdate,
    current_user: User = Depends(auth_service.require_role(UserRole.SELLER)),
    db: AsyncSession = Depends(get_write_db)
):
    """賣家更新商品"""
    product = await product_repo.get(db, id=product_id)
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found"
        )
    
    if product.seller_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not enough permissions"
        )
    
    update_data = product_in.model_dump(exclude_unset=True)
    updated_product = await product_repo.update(db, db_obj=product, obj_in=update_data)
    return updated_product


@router.delete("/{product_id}")
async def delete_product(
    product_id: int,
    current_user: User = Depends(auth_service.require_role(UserRole.SELLER)),
    db: AsyncSession = Depends(get_write_db)
):
    """賣家刪除商品（軟刪除）"""
    product = await product_repo.get(db, id=product_id)
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found"
        )
    
    if product.seller_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not enough permissions"
        )
    
    await product_repo.update(db, db_obj=product, obj_in={"is_active": False})
    return {"message": "Product deleted successfully"}
EOF
echo -e "  ${GREEN}✓${NC} app/routers/products.py"
((FILE_COUNT++))

# app/routers/cart.py
cat > app/routers/cart.py << 'EOF'
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_write_db, get_read_db
from app.repositories.cart import cart_repo
from app.schemas.cart import Cart, CartItem, CartItemCreate, CartItemUpdate
from app.schemas.user import User
from app.services.auth import auth_service
from app.services.cart import cart_service

router = APIRouter(prefix="/cart", tags=["購物車"])


@router.get("/", response_model=Cart)
async def get_cart(
    current_user: User = Depends(auth_service.get_current_active_user),
    db: AsyncSession = Depends(get_read_db)
):
    """取得購物車內容"""
    return await cart_service.get_user_cart(db, current_user.id)


@router.post("/items", response_model=CartItem)
async def add_to_cart(
    item_in: CartItemCreate,
    current_user: User = Depends(auth_service.get_current_active_user),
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
    current_user: User = Depends(auth_service.get_current_active_user),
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
    current_user: User = Depends(auth_service.get_current_active_user),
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
    current_user: User = Depends(auth_service.get_current_active_user),
    db: AsyncSession = Depends(get_write_db)
):
    """清空購物車"""
    await cart_repo.clear_cart(db, current_user.id)
    return {"message": "Cart cleared"}
EOF
echo -e "  ${GREEN}✓${NC} app/routers/cart.py"
((FILE_COUNT++))

# app/routers/orders.py
cat > app/routers/orders.py << 'EOF'
from typing import List
from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_write_db, get_read_db
from app.repositories.order import order_repo
from app.schemas.order import Order, OrderCreate, OrderUpdate
from app.schemas.user import User
from app.services.auth import auth_service
from app.services.order import order_service
from app.models.user import UserRole

router = APIRouter(prefix="/orders", tags=["訂單"])


@router.post("/", response_model=Order)
async def create_order(
    order_in: OrderCreate,
    current_user: User = Depends(auth_service.get_current_active_user),
    db: AsyncSession = Depends(get_write_db)
):
    """從購物車建立訂單"""
    return await order_service.create_order_from_cart(db, current_user.id, order_in)


@router.get("/", response_model=List[Order])
async def get_my_orders(
    skip: int = 0,
    limit: int = Query(default=20, le=100),
    current_user: User = Depends(auth_service.get_current_active_user),
    db: AsyncSession = Depends(get_read_db)
):
    """取得我的訂單列表"""
    return await order_repo.get_user_orders(db, current_user.id, skip, limit)


@router.get("/{order_id}", response_model=Order)
async def get_order(
    order_id: int,
    current_user: User = Depends(auth_service.get_current_active_user),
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
    current_user: User = Depends(auth_service.get_current_active_user),
    db: AsyncSession = Depends(get_write_db)
):
    """模擬訂單付款"""
    return await order_service.simulate_payment(db, order_id, current_user.id)


@router.put("/{order_id}", response_model=Order)
async def update_order_status(
    order_id: int,
    order_in: OrderUpdate,
    current_user: User = Depends(auth_service.require_role(UserRole.SELLER)),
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
EOF
echo -e "  ${GREEN}✓${NC} app/routers/orders.py"
((FILE_COUNT++))

echo ""
echo -e "${GREEN}✅ 所有檔案建立完成！${NC}"
echo -e "${BLUE}共建立 ${FILE_COUNT} 個路由檔案${NC}"
echo ""
