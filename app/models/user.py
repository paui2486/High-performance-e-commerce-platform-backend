from sqlalchemy import Column, String, Boolean, Enum, Integer, Text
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
    # 改密碼 / 登出所有裝置 / 停用時 +1；token 內的版本不同即失效（app/dependencies/auth.py）
    token_version = Column(Integer, nullable=False, default=0, server_default="0")
    
    products = relationship("Product", back_populates="seller")
    orders = relationship("Order", back_populates="buyer", foreign_keys="Order.buyer_id")
    cart_items = relationship("CartItem", back_populates="user")
