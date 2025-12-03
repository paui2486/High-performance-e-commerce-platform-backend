#!/bin/bash

# ============================================================================
# 自動生成所有缺失的應用程式檔案
# 執行此腳本將建立完整的電商平台後端程式碼
# ============================================================================

set -e

GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
NC='\033[0m'

echo -e "${BLUE}"
echo "╔════════════════════════════════════════════════════════════╗"
echo "║     🚀 自動生成電商平台所有程式碼檔案                     ║"
echo "╚════════════════════════════════════════════════════════════╝"
echo -e "${NC}"
echo ""

# 確認在專案根目錄
if [ ! -d "app" ]; then
    echo -e "${YELLOW}⚠️  請在專案根目錄執行此腳本${NC}"
    exit 1
fi

FILE_COUNT=0

# ============================================================================
# 1. Models - 資料庫模型
# ============================================================================
echo -e "${YELLOW}📦 建立 Models (資料庫模型)...${NC}"

# app/models/base.py
cat > app/models/base.py << 'EOF'
from sqlalchemy import Column, Integer, DateTime, func
from sqlalchemy.ext.declarative import declared_attr
from app.database import Base


class BaseModel(Base):
    __abstract__ = True
    
    @declared_attr
    def __tablename__(cls) -> str:
        return cls.__name__.lower()
    
    id = Column(Integer, primary_key=True, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
EOF
echo -e "  ${GREEN}✓${NC} app/models/base.py"
((FILE_COUNT++))

# app/models/user.py
cat > app/models/user.py << 'EOF'
from sqlalchemy import Column, String, Boolean, Enum, Text
from sqlalchemy.orm import relationship
import enum
from app.models.base import BaseModel


class UserRole(str, enum.Enum):
    BUYER = "buyer"
    SELLER = "seller"
    ADMIN = "admin"


class User(BaseModel):
    __tablename__ = "users"
    
    email = Column(String(255), unique=True, index=True, nullable=False)
    username = Column(String(100), unique=True, index=True, nullable=False)
    hashed_password = Column(String(255), nullable=False)
    full_name = Column(String(200))
    phone = Column(String(20))
    address = Column(Text)
    role = Column(Enum(UserRole), default=UserRole.BUYER, nullable=False)
    is_active = Column(Boolean, default=True)
    is_verified = Column(Boolean, default=False)
    
    products = relationship("Product", back_populates="seller")
    orders = relationship("Order", back_populates="buyer")
    cart_items = relationship("CartItem", back_populates="user")
EOF
echo -e "  ${GREEN}✓${NC} app/models/user.py"
((FILE_COUNT++))

# app/models/product.py
cat > app/models/product.py << 'EOF'
from sqlalchemy import Column, String, Text, Numeric, Integer, Boolean, ForeignKey
from sqlalchemy.orm import relationship
from app.models.base import BaseModel


class Product(BaseModel):
    __tablename__ = "products"
    
    name = Column(String(200), nullable=False, index=True)
    description = Column(Text)
    price = Column(Numeric(10, 2), nullable=False)
    stock_quantity = Column(Integer, default=0)
    category = Column(String(100), index=True)
    image_url = Column(String(500))
    is_active = Column(Boolean, default=True)
    seller_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    
    seller = relationship("User", back_populates="products")
    order_items = relationship("OrderItem", back_populates="product")
    cart_items = relationship("CartItem", back_populates="product")
EOF
echo -e "  ${GREEN}✓${NC} app/models/product.py"
((FILE_COUNT++))

# app/models/cart.py
cat > app/models/cart.py << 'EOF'
from sqlalchemy import Column, Integer, ForeignKey, UniqueConstraint
from sqlalchemy.orm import relationship
from app.models.base import BaseModel


class CartItem(BaseModel):
    __tablename__ = "cart_items"
    
    quantity = Column(Integer, default=1)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False)
    
    user = relationship("User", back_populates="cart_items")
    product = relationship("Product", back_populates="cart_items")
    
    __table_args__ = (UniqueConstraint('user_id', 'product_id', name='_user_product_cart_uc'),)
EOF
echo -e "  ${GREEN}✓${NC} app/models/cart.py"
((FILE_COUNT++))

# app/models/order.py
cat > app/models/order.py << 'EOF'
from sqlalchemy import Column, String, Numeric, Integer, ForeignKey, Enum, Text
from sqlalchemy.orm import relationship
import enum
from app.models.base import BaseModel


class OrderStatus(str, enum.Enum):
    PENDING = "pending"
    PAID = "paid"
    PROCESSING = "processing"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"


class PaymentStatus(str, enum.Enum):
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"
    REFUNDED = "refunded"


class Order(BaseModel):
    __tablename__ = "orders"
    
    order_number = Column(String(50), unique=True, index=True, nullable=False)
    total_amount = Column(Numeric(10, 2), nullable=False)
    status = Column(Enum(OrderStatus), default=OrderStatus.PENDING)
    payment_status = Column(Enum(PaymentStatus), default=PaymentStatus.PENDING)
    shipping_address = Column(Text, nullable=False)
    notes = Column(Text)
    buyer_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    
    buyer = relationship("User", back_populates="orders")
    order_items = relationship("OrderItem", back_populates="order", cascade="all, delete-orphan")


class OrderItem(BaseModel):
    __tablename__ = "order_items"
    
    quantity = Column(Integer, nullable=False)
    unit_price = Column(Numeric(10, 2), nullable=False)
    total_price = Column(Numeric(10, 2), nullable=False)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False)
    
    order = relationship("Order", back_populates="order_items")
    product = relationship("Product", back_populates="order_items")
EOF
echo -e "  ${GREEN}✓${NC} app/models/order.py"
((FILE_COUNT++))

echo ""

# ============================================================================
# 2. Schemas - Pydantic 驗證模型
# ============================================================================
echo -e "${YELLOW}📋 建立 Schemas (資料驗證模型)...${NC}"

# app/schemas/user.py
cat > app/schemas/user.py << 'EOF'
from pydantic import BaseModel, EmailStr, field_validator
from typing import Optional
from app.models.user import UserRole


class UserBase(BaseModel):
    email: EmailStr
    username: str
    full_name: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    role: UserRole = UserRole.BUYER


class UserCreate(UserBase):
    password: str
    
    @field_validator('password')
    @classmethod
    def validate_password(cls, v):
        if len(v) < 8:
            raise ValueError('密碼長度至少需要 8 個字元')
        return v


class UserUpdate(BaseModel):
    full_name: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None


class UserInDB(UserBase):
    id: int
    is_active: bool
    is_verified: bool
    
    class Config:
        from_attributes = True


class User(UserInDB):
    pass


class Token(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"


class TokenPayload(BaseModel):
    sub: Optional[int] = None
EOF
echo -e "  ${GREEN}✓${NC} app/schemas/user.py"
((FILE_COUNT++))

# app/schemas/product.py
cat > app/schemas/product.py << 'EOF'
from pydantic import BaseModel, field_validator
from typing import Optional
from decimal import Decimal


class ProductBase(BaseModel):
    name: str
    description: Optional[str] = None
    price: Decimal
    stock_quantity: int = 0
    category: Optional[str] = None
    image_url: Optional[str] = None
    
    @field_validator('price')
    @classmethod
    def validate_price(cls, v):
        if v <= 0:
            raise ValueError('價格必須大於 0')
        return v


class ProductCreate(ProductBase):
    pass


class ProductUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    price: Optional[Decimal] = None
    stock_quantity: Optional[int] = None
    category: Optional[str] = None
    image_url: Optional[str] = None
    is_active: Optional[bool] = None


class ProductInDB(ProductBase):
    id: int
    seller_id: int
    is_active: bool
    
    class Config:
        from_attributes = True


class Product(ProductInDB):
    pass
EOF
echo -e "  ${GREEN}✓${NC} app/schemas/product.py"
((FILE_COUNT++))

# app/schemas/cart.py
cat > app/schemas/cart.py << 'EOF'
from pydantic import BaseModel, field_validator
from typing import List, Optional
from decimal import Decimal
from app.schemas.product import Product


class CartItemBase(BaseModel):
    product_id: int
    quantity: int
    
    @field_validator('quantity')
    @classmethod
    def validate_quantity(cls, v):
        if v <= 0:
            raise ValueError('數量必須大於 0')
        return v


class CartItemCreate(CartItemBase):
    pass


class CartItemUpdate(BaseModel):
    quantity: int
    
    @field_validator('quantity')
    @classmethod
    def validate_quantity(cls, v):
        if v <= 0:
            raise ValueError('數量必須大於 0')
        return v


class CartItemInDB(CartItemBase):
    id: int
    user_id: int
    
    class Config:
        from_attributes = True


class CartItem(CartItemInDB):
    product: Product
    subtotal: Optional[Decimal] = None


class Cart(BaseModel):
    items: List[CartItem]
    total_amount: Decimal
EOF
echo -e "  ${GREEN}✓${NC} app/schemas/cart.py"
((FILE_COUNT++))

# app/schemas/order.py
cat > app/schemas/order.py << 'EOF'
from pydantic import BaseModel, field_validator
from typing import List, Optional
from decimal import Decimal
from datetime import datetime
from app.models.order import OrderStatus, PaymentStatus
from app.schemas.product import Product


class OrderItemBase(BaseModel):
    product_id: int
    quantity: int
    unit_price: Decimal
    
    @field_validator('quantity')
    @classmethod
    def validate_quantity(cls, v):
        if v <= 0:
            raise ValueError('數量必須大於 0')
        return v


class OrderItemCreate(OrderItemBase):
    pass


class OrderItemInDB(OrderItemBase):
    id: int
    order_id: int
    total_price: Decimal
    
    class Config:
        from_attributes = True


class OrderItem(OrderItemInDB):
    product: Product


class OrderBase(BaseModel):
    shipping_address: str
    notes: Optional[str] = None


class OrderCreate(OrderBase):
    pass


class OrderUpdate(BaseModel):
    status: Optional[OrderStatus] = None
    payment_status: Optional[PaymentStatus] = None
    notes: Optional[str] = None


class OrderInDB(OrderBase):
    id: int
    order_number: str
    total_amount: Decimal
    status: OrderStatus
    payment_status: PaymentStatus
    buyer_id: int
    created_at: datetime
    updated_at: datetime
    
    class Config:
        from_attributes = True


class Order(OrderInDB):
    order_items: List[OrderItem] = []
EOF
echo -e "  ${GREEN}✓${NC} app/schemas/order.py"
((FILE_COUNT++))

echo ""

# ============================================================================
# 3. Utils - 工具函式
# ============================================================================
echo -e "${YELLOW}🔧 建立 Utils (工具函式)...${NC}"

# app/utils/security.py
cat > app/utils/security.py << 'EOF'
from datetime import datetime, timedelta
from typing import Any, Union, Optional
from jose import jwt, JWTError
from passlib.context import CryptContext
from app.config import get_settings
import secrets

settings = get_settings()
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def create_access_token(subject: Union[str, Any], expires_delta: timedelta = None) -> str:
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES)
    
    to_encode = {"exp": expire, "sub": str(subject), "type": "access"}
    encoded_jwt = jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
    return encoded_jwt


def create_refresh_token(subject: Union[str, Any], expires_delta: timedelta = None) -> str:
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(days=settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS)
    
    jti = secrets.token_urlsafe(32)
    to_encode = {"exp": expire, "sub": str(subject), "type": "refresh", "jti": jti}
    encoded_jwt = jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
    return encoded_jwt


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)


def decode_token(token: str) -> Optional[dict]:
    try:
        payload = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
        return payload
    except JWTError:
        return None
EOF
echo -e "  ${GREEN}✓${NC} app/utils/security.py"
((FILE_COUNT++))

# app/utils/rate_limit.py
cat > app/utils/rate_limit.py << 'EOF'
from fastapi import Request
from fastapi.responses import JSONResponse
import time
from typing import Callable
from app.database import redis_client
from app.config import get_settings

settings = get_settings()


class DistributedRateLimiter:
    def __init__(self, requests: int = None, window: int = None):
        self.requests = requests or settings.RATE_LIMIT_REQUESTS
        self.window = window or settings.RATE_LIMIT_WINDOW
    
    async def __call__(self, request: Request, call_next: Callable):
        client_ip = request.client.host
        if "x-forwarded-for" in request.headers:
            client_ip = request.headers["x-forwarded-for"].split(",")[0].strip()
        
        key = f"rate_limit:{client_ip}"
        
        try:
            current_time = int(time.time())
            pipeline = redis_client.pipeline()
            pipeline.zremrangebyscore(key, 0, current_time - self.window)
            pipeline.zcard(key)
            pipeline.zadd(key, {str(current_time): current_time})
            pipeline.expire(key, self.window)
            
            results = await pipeline.execute()
            request_count = results[1]
            
            if request_count >= self.requests:
                return JSONResponse(
                    status_code=429,
                    content={
                        "detail": "Rate limit exceeded. Please try again later.",
                        "requests_per_window": self.requests,
                        "window_seconds": self.window
                    }
                )
        except Exception as e:
            print(f"Rate limiter error: {e}")
        
        response = await call_next(request)
        return response
EOF
echo -e "  ${GREEN}✓${NC} app/utils/rate_limit.py"
((FILE_COUNT++))

echo ""

# ============================================================================
# 待續 (檔案太長，分成兩部分)
# ============================================================================

echo -e "${BLUE}第一部分完成！共建立 ${FILE_COUNT} 個檔案${NC}"
echo -e "${YELLOW}請執行第二部分腳本... (繼續)${NC}"
EOF

chmod +x generate_missing_files.sh
echo -e "${GREEN}✅ 腳本已建立！${NC}"
