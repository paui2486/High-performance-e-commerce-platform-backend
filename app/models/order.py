from datetime import timedelta

from sqlalchemy import Column, String, Numeric, Integer, ForeignKey, Enum, Text, Index, text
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
    # 下單 Idempotency-Key（client 產生，per buyer 唯一）。與訂單同一筆交易寫入，
    # 重送的請求一定找得到第一次建立的訂單，不會因 app 在 commit 後當機而重複下單
    idempotency_key = Column(String(64), nullable=True)
    
    buyer = relationship("User", back_populates="orders")
    order_items = relationship("OrderItem", back_populates="order", cascade="all, delete-orphan")

    __table_args__ = (
        # 「我的訂單」：WHERE buyer_id = ? ORDER BY created_at DESC
        Index("ix_orders_buyer_id_created_at", "buyer_id", "created_at"),
        # 逾時掃描：WHERE status = 'PENDING' AND created_at < cutoff。
        # 部分索引只包含待付款訂單，訂單表再大，索引也只有「目前待付款」那一小部分
        Index("ix_orders_pending_created_at", "created_at",
              postgresql_where=text("status = 'PENDING'")),
        # 同一買家的同一個 key 只能對應一筆訂單；部分索引不收錄沒有帶 key 的訂單
        Index("uq_orders_buyer_idempotency_key", "buyer_id", "idempotency_key", unique=True,
              postgresql_where=text("idempotency_key IS NOT NULL")),
    )

    @property
    def payment_deadline(self):
        """待付款訂單的付款期限；其他狀態為 None。"""
        if self.status != OrderStatus.PENDING or self.created_at is None:
            return None
        from app.config import get_settings
        return self.created_at + timedelta(minutes=get_settings().ORDER_PAYMENT_TIMEOUT_MINUTES)


class OrderItem(BaseModel):
    __tablename__ = "order_items"
    
    quantity = Column(Integer, nullable=False)
    unit_price = Column(Numeric(10, 2), nullable=False)
    total_price = Column(Numeric(10, 2), nullable=False)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False, index=True)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, index=True)
    
    order = relationship("Order", back_populates="order_items")
    product = relationship("Product", back_populates="order_items")
