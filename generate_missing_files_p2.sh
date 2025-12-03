#!/bin/bash

# ============================================================================
# 自動生成所有缺失的應用程式檔案 - 第二部分
# Repositories, Services, Routers
# ============================================================================

set -e

GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
NC='\033[0m'

echo -e "${BLUE}繼續建立檔案（第二部分）...${NC}"
echo ""

FILE_COUNT=0

# 確認在專案根目錄
if [ ! -d "app" ]; then
    echo -e "${YELLOW}⚠️  請在專案根目錄執行此腳本${NC}"
    exit 1
fi

# ============================================================================
# 4. Repositories - 資料存取層
# ============================================================================
echo -e "${YELLOW}💾 建立 Repositories (資料存取層)...${NC}"

# app/repositories/base.py
cat > app/repositories/base.py <<'REPO_BASE_EOF'
from typing import Generic, TypeVar, Type, Optional, List, Any
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.base import BaseModel

ModelType = TypeVar("ModelType", bound=BaseModel)


class BaseRepository(Generic[ModelType]):
    def __init__(self, model: Type[ModelType]):
        self.model = model
    
    async def get(self, db: AsyncSession, id: Any) -> Optional[ModelType]:
        result = await db.execute(select(self.model).where(self.model.id == id))
        return result.scalar_one_or_none()
    
    async def get_multi(
        self, 
        db: AsyncSession, 
        *, 
        skip: int = 0, 
        limit: int = 100,
        **filters
    ) -> List[ModelType]:
        query = select(self.model)
        
        for key, value in filters.items():
            if hasattr(self.model, key) and value is not None:
                query = query.where(getattr(self.model, key) == value)
        
        query = query.offset(skip).limit(limit)
        result = await db.execute(query)
        return list(result.scalars().all())
    
    async def create(self, db: AsyncSession, *, obj_in: dict) -> ModelType:
        db_obj = self.model(**obj_in)
        db.add(db_obj)
        await db.flush()
        await db.refresh(db_obj)
        return db_obj
    
    async def update(
        self, 
        db: AsyncSession, 
        *, 
        db_obj: ModelType, 
        obj_in: dict
    ) -> ModelType:
        for field, value in obj_in.items():
            if hasattr(db_obj, field):
                setattr(db_obj, field, value)
        
        await db.flush()
        await db.refresh(db_obj)
        return db_obj
    
    async def remove(self, db: AsyncSession, *, id: int) -> Optional[ModelType]:
        result = await db.execute(select(self.model).where(self.model.id == id))
        obj = result.scalar_one_or_none()
        if obj:
            await db.delete(obj)
            await db.flush()
        return obj
REPO_BASE_EOF
echo -e "  ${GREEN}✓${NC} app/repositories/base.py"
((FILE_COUNT++))

# app/repositories/user.py
cat > app/repositories/user.py << 'EOF'
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.user import User
from app.repositories.base import BaseRepository


class UserRepository(BaseRepository[User]):
    def __init__(self):
        super().__init__(User)
    
    async def get_by_email(self, db: AsyncSession, *, email: str) -> Optional[User]:
        result = await db.execute(select(User).where(User.email == email))
        return result.scalar_one_or_none()
    
    async def get_by_username(self, db: AsyncSession, *, username: str) -> Optional[User]:
        result = await db.execute(select(User).where(User.username == username))
        return result.scalar_one_or_none()


user_repo = UserRepository()
EOF
echo -e "  ${GREEN}✓${NC} app/repositories/user.py"
((FILE_COUNT++))

# app/repositories/product.py
cat > app/repositories/product.py << 'EOF'
from typing import List, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_, or_
from app.models.product import Product
from app.repositories.base import BaseRepository


class ProductRepository(BaseRepository[Product]):
    def __init__(self):
        super().__init__(Product)
    
    async def get_active_products(
        self, 
        db: AsyncSession, 
        skip: int = 0, 
        limit: int = 100,
        category: Optional[str] = None,
        search: Optional[str] = None
    ) -> List[Product]:
        query = select(Product).where(Product.is_active == True)
        
        if category:
            query = query.where(Product.category == category)
        
        if search:
            query = query.where(
                or_(
                    Product.name.ilike(f"%{search}%"),
                    Product.description.ilike(f"%{search}%")
                )
            )
        
        query = query.offset(skip).limit(limit)
        result = await db.execute(query)
        return list(result.scalars().all())
    
    async def update_stock(
        self, 
        db: AsyncSession, 
        product_id: int, 
        quantity_change: int
    ) -> Optional[Product]:
        product = await self.get(db, id=product_id)
        if product and product.stock_quantity + quantity_change >= 0:
            product.stock_quantity += quantity_change
            await db.flush()
            await db.refresh(product)
            return product
        return None


product_repo = ProductRepository()
EOF
echo -e "  ${GREEN}✓${NC} app/repositories/product.py"
((FILE_COUNT++))

# app/repositories/cart.py
cat > app/repositories/cart.py << 'EOF'
from typing import List, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_
from sqlalchemy.orm import selectinload
from app.models.cart import CartItem
from app.repositories.base import BaseRepository


class CartRepository(BaseRepository[CartItem]):
    def __init__(self):
        super().__init__(CartItem)
    
    async def get_user_cart_items(self, db: AsyncSession, user_id: int) -> List[CartItem]:
        query = select(CartItem).options(
            selectinload(CartItem.product)
        ).where(CartItem.user_id == user_id)
        
        result = await db.execute(query)
        return list(result.scalars().all())
    
    async def get_cart_item(
        self, 
        db: AsyncSession, 
        user_id: int, 
        product_id: int
    ) -> Optional[CartItem]:
        query = select(CartItem).where(
            and_(CartItem.user_id == user_id, CartItem.product_id == product_id)
        )
        result = await db.execute(query)
        return result.scalar_one_or_none()
    
    async def add_to_cart(
        self, 
        db: AsyncSession, 
        user_id: int, 
        product_id: int, 
        quantity: int
    ) -> CartItem:
        existing_item = await self.get_cart_item(db, user_id, product_id)
        
        if existing_item:
            existing_item.quantity += quantity
            await db.flush()
            await db.refresh(existing_item)
            return existing_item
        else:
            cart_item_data = {
                "user_id": user_id,
                "product_id": product_id,
                "quantity": quantity
            }
            return await self.create(db, obj_in=cart_item_data)
    
    async def clear_cart(self, db: AsyncSession, user_id: int) -> None:
        cart_items = await self.get_user_cart_items(db, user_id)
        for item in cart_items:
            await db.delete(item)
        await db.flush()


cart_repo = CartRepository()
EOF
echo -e "  ${GREEN}✓${NC} app/repositories/cart.py"
((FILE_COUNT++))

# app/repositories/order.py
cat > app/repositories/order.py << 'EOF'
from typing import List, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc
from sqlalchemy.orm import selectinload
from app.models.order import Order, OrderItem
from app.repositories.base import BaseRepository
import uuid


class OrderRepository(BaseRepository[Order]):
    def __init__(self):
        super().__init__(Order)
    
    async def create_order_with_items(
        self, 
        db: AsyncSession, 
        order_data: dict, 
        order_items_data: List[dict]
    ) -> Order:
        order_number = f"ORD-{uuid.uuid4().hex[:12].upper()}"
        order_data["order_number"] = order_number
        
        order = await self.create(db, obj_in=order_data)
        
        for item_data in order_items_data:
            item_data["order_id"] = order.id
            db.add(OrderItem(**item_data))
        
        await db.flush()
        await db.refresh(order)
        return order
    
    async def get_user_orders(
        self, 
        db: AsyncSession, 
        user_id: int, 
        skip: int = 0, 
        limit: int = 100
    ) -> List[Order]:
        query = select(Order).options(
            selectinload(Order.order_items).selectinload(OrderItem.product)
        ).where(Order.buyer_id == user_id).order_by(desc(Order.created_at))
        
        query = query.offset(skip).limit(limit)
        result = await db.execute(query)
        return list(result.scalars().all())
    
    async def get_order_with_items(
        self, 
        db: AsyncSession, 
        order_id: int
    ) -> Optional[Order]:
        query = select(Order).options(
            selectinload(Order.order_items).selectinload(OrderItem.product)
        ).where(Order.id == order_id)
        
        result = await db.execute(query)
        return result.scalar_one_or_none()


order_repo = OrderRepository()
EOF
echo -e "  ${GREEN}✓${NC} app/repositories/order.py"
((FILE_COUNT++))

echo ""

# ============================================================================
# 5. Services - 業務邏輯層
# ============================================================================
echo -e "${YELLOW}⚙️  建立 Services (業務邏輯層)...${NC}"

# app/services/auth.py
cat > app/services/auth.py << 'EOF'
from typing import Optional
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_read_db, redis_client
from app.repositories.user import user_repo
from app.utils.security import decode_token
from app.models.user import User

security = HTTPBearer()


class AuthService:
    @staticmethod
    async def get_current_user(
        credentials: HTTPAuthorizationCredentials = Depends(security),
        db: AsyncSession = Depends(get_read_db)
    ) -> User:
        credentials_exception = HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
        
        token = credentials.credentials
        payload = decode_token(token)
        
        if payload is None or payload.get("type") != "access":
            raise credentials_exception
        
        user_id: int = payload.get("sub")
        if user_id is None:
            raise credentials_exception
        
        blacklisted = await redis_client.get(f"blacklist:{token}")
        if blacklisted:
            raise credentials_exception
        
        user = await user_repo.get(db, id=user_id)
        if user is None:
            raise credentials_exception
        
        return user
    
    @staticmethod
    async def get_current_active_user(
        current_user: User = Depends(get_current_user)
    ) -> User:
        if not current_user.is_active:
            raise HTTPException(status_code=400, detail="Inactive user")
        return current_user
    
    @staticmethod
    def require_role(required_role: str):
        async def role_checker(current_user: User = Depends(get_current_active_user)) -> User:
            if current_user.role != required_role:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Insufficient permissions"
                )
            return current_user
        return role_checker
    
    @staticmethod
    async def revoke_token(token: str):
        payload = decode_token(token)
        if payload:
            exp = payload.get("exp")
            if exp:
                import time
                remaining_time = exp - int(time.time())
                if remaining_time > 0:
                    await redis_client.setex(f"blacklist:{token}", remaining_time, "1")


auth_service = AuthService()
EOF
echo -e "  ${GREEN}✓${NC} app/services/auth.py"
((FILE_COUNT++))

# app/services/cart.py
cat > app/services/cart.py << 'EOF'
from decimal import Decimal
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import HTTPException, status
from app.repositories.cart import cart_repo
from app.repositories.product import product_repo
from app.schemas.cart import Cart, CartItem as CartItemSchema


class CartService:
    @staticmethod
    async def get_user_cart(db: AsyncSession, user_id: int) -> Cart:
        cart_items = await cart_repo.get_user_cart_items(db, user_id)
        
        cart_items_with_subtotal = []
        total_amount = Decimal('0.00')
        
        for item in cart_items:
            if not item.product.is_active:
                continue
            
            subtotal = item.product.price * item.quantity
            
            cart_item_schema = CartItemSchema(
                id=item.id,
                user_id=item.user_id,
                product_id=item.product_id,
                quantity=item.quantity,
                product=item.product,
                subtotal=subtotal
            )
            
            cart_items_with_subtotal.append(cart_item_schema)
            total_amount += subtotal
        
        return Cart(items=cart_items_with_subtotal, total_amount=total_amount)
    
    @staticmethod
    async def add_to_cart(
        db: AsyncSession, 
        user_id: int, 
        product_id: int, 
        quantity: int
    ) -> CartItemSchema:
        product = await product_repo.get(db, id=product_id)
        if not product or not product.is_active:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Product not found or inactive"
            )
        
        if product.stock_quantity < quantity:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Insufficient stock"
            )
        
        cart_item = await cart_repo.add_to_cart(db, user_id, product_id, quantity)
        updated_item = await cart_repo.get_cart_item(db, user_id, product_id)
        await db.refresh(updated_item, ["product"])
        
        subtotal = updated_item.product.price * updated_item.quantity
        
        return CartItemSchema(
            id=updated_item.id,
            user_id=updated_item.user_id,
            product_id=updated_item.product_id,
            quantity=updated_item.quantity,
            product=updated_item.product,
            subtotal=subtotal
        )


cart_service = CartService()
EOF
echo -e "  ${GREEN}✓${NC} app/services/cart.py"
((FILE_COUNT++))

# app/services/order.py
cat > app/services/order.py << 'EOF'
from decimal import Decimal
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import HTTPException, status
from app.repositories.order import order_repo
from app.repositories.cart import cart_repo
from app.repositories.product import product_repo
from app.models.order import OrderStatus, PaymentStatus
from app.schemas.order import Order, OrderCreate


class OrderService:
    @staticmethod
    async def create_order_from_cart(
        db: AsyncSession, 
        user_id: int, 
        order_in: OrderCreate
    ) -> Order:
        cart_items = await cart_repo.get_user_cart_items(db, user_id)
        
        if not cart_items:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cart is empty"
            )
        
        total_amount = Decimal('0.00')
        order_items_data = []
        
        for cart_item in cart_items:
            product = cart_item.product
            
            if not product.is_active:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Product '{product.name}' is no longer available"
                )
            
            if product.stock_quantity < cart_item.quantity:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Insufficient stock for product '{product.name}'"
                )
            
            item_total = product.price * cart_item.quantity
            total_amount += item_total
            
            order_items_data.append({
                "product_id": cart_item.product_id,
                "quantity": cart_item.quantity,
                "unit_price": product.price,
                "total_price": item_total
            })
        
        order_data = {
            "buyer_id": user_id,
            "total_amount": total_amount,
            "status": OrderStatus.PENDING,
            "payment_status": PaymentStatus.PENDING,
            "shipping_address": order_in.shipping_address,
            "notes": order_in.notes
        }
        
        order = await order_repo.create_order_with_items(db, order_data, order_items_data)
        
        for cart_item in cart_items:
            await product_repo.update_stock(db, cart_item.product_id, -cart_item.quantity)
        
        await cart_repo.clear_cart(db, user_id)
        
        return await order_repo.get_order_with_items(db, order.id)
    
    @staticmethod
    async def simulate_payment(db: AsyncSession, order_id: int, user_id: int) -> Order:
        order = await order_repo.get_order_with_items(db, order_id)
        
        if not order or order.buyer_id != user_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Order not found"
            )
        
        if order.status != OrderStatus.PENDING:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Order cannot be paid"
            )
        
        update_data = {
            "status": OrderStatus.PAID,
            "payment_status": PaymentStatus.COMPLETED
        }
        
        updated_order = await order_repo.update(db, db_obj=order, obj_in=update_data)
        return await order_repo.get_order_with_items(db, updated_order.id)


order_service = OrderService()
EOF
echo -e "  ${GREEN}✓${NC} app/services/order.py"
((FILE_COUNT++))

echo ""
echo -e "${BLUE}第二部分進度：已建立 ${FILE_COUNT} 個檔案${NC}"
echo -e "${YELLOW}即將建立路由（Routers）...${NC}"
sleep 1
