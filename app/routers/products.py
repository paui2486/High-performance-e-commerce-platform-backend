from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, status, Query
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_write_db, get_read_db
from app.repositories.product import product_repo
from app.repositories.user import user_repo
from app.schemas.product import Product, ProductCreate, ProductUpdate
from app.schemas.user import User
from app.utils.security import decode_token
from app.models.user import UserRole

router = APIRouter(prefix="/products", tags=["商品"])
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
    current_user: User = Depends(require_seller),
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
    current_user: User = Depends(require_seller),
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
    current_user: User = Depends(require_seller),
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
