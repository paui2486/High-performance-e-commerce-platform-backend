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


class Checkout(BaseModel):
    """
    一次結帳。購物車含多個賣家的商品時，結帳會依賣家拆成多筆訂單（每筆訂單只屬於一個賣家），
    由同一筆 checkout 串起來：買家一次付款、一個 Idempotency-Key；各賣家各自出貨、取消、退款。
    """
    __tablename__ = "checkouts"

    checkout_number = Column(String(50), unique=True, nullable=False)
    buyer_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    total_amount = Column(Numeric(10, 2), nullable=False)
    shipping_address = Column(Text, nullable=False)
    notes = Column(Text)
    # 下單 Idempotency-Key（client 產生，per buyer 唯一）。與 checkout / 訂單同一筆交易寫入
    idempotency_key = Column(String(64), nullable=True)

    orders = relationship("Order", back_populates="checkout", order_by="Order.id")

    __table_args__ = (
        Index("uq_checkouts_buyer_idempotency_key", "buyer_id", "idempotency_key", unique=True,
              postgresql_where=text("idempotency_key IS NOT NULL")),
    )

    @property
    def payment_deadline(self):
        if self.created_at is None:
            return None
        from app.config import get_settings
        return self.created_at + timedelta(minutes=get_settings().ORDER_PAYMENT_TIMEOUT_MINUTES)


class Order(BaseModel):
    __tablename__ = "orders"
    
    order_number = Column(String(50), unique=True, index=True, nullable=False)
    total_amount = Column(Numeric(10, 2), nullable=False)
    status = Column(Enum(OrderStatus), default=OrderStatus.PENDING)
    payment_status = Column(Enum(PaymentStatus), default=PaymentStatus.PENDING)
    shipping_address = Column(Text, nullable=False)
    notes = Column(Text)
    buyer_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    # 0004–0007 的舊訂單在此記錄 Idempotency-Key；拆單後改記在 checkouts（migration 0008 已複製過去）。
    # 新訂單不再寫入，欄位保留給舊資料與舊版程式碼相容。
    idempotency_key = Column(String(64), nullable=True)
    checkout_id = Column(Integer, ForeignKey("checkouts.id"), nullable=False)
    # 這筆訂單的賣家（訂單內所有商品都屬於他）。NULL 只出現在拆單功能上線前建立的跨賣家舊訂單，僅管理員能處理
    seller_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    # 秒殺訂單所屬的活動（app/services/flash_sale.py）；一般訂單為 NULL
    flash_sale_id = Column(Integer, ForeignKey("flash_sales.id"), nullable=True)

    buyer = relationship("User", back_populates="orders", foreign_keys=[buyer_id])
    checkout = relationship("Checkout", back_populates="orders")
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
        # 付款：同一筆 checkout 的所有訂單一起更新
        Index("ix_orders_checkout_id", "checkout_id"),
        # 賣家的訂單列表：WHERE seller_id = ? ORDER BY created_at DESC
        Index("ix_orders_seller_id_created_at", "seller_id", "created_at"),
        # 每人每場秒殺限購一單：Redis 已擋掉重複搶購，這是 DB 層的最後防線，也讓 worker 重複處理同一筆時可以去重
        Index("uq_orders_flash_sale_buyer", "flash_sale_id", "buyer_id", unique=True,
              postgresql_where=text("flash_sale_id IS NOT NULL")),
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
