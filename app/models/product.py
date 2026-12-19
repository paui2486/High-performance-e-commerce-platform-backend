from typing import Optional

from sqlalchemy import Column, String, Text, Numeric, Integer, Boolean, ForeignKey, Index, CheckConstraint, text
from sqlalchemy.ext.hybrid import hybrid_method, hybrid_property
from sqlalchemy.orm import relationship
from app.models.base import BaseModel

# 不可購買的原因（GET /cart/ 的 unavailable_reason）
UNAVAILABLE_INACTIVE = "inactive"                    # 商品層級：結帳時略過、留在購物車
UNAVAILABLE_INSUFFICIENT_STOCK = "insufficient_stock"  # 數量層級：結帳失敗，需調整數量


class Product(BaseModel):
    __tablename__ = "products"
    
    name = Column(String(200), nullable=False, index=True)
    description = Column(Text)
    price = Column(Numeric(10, 2), nullable=False)
    # NOT NULL（migration 0005）：NULL 會讓可購買判斷在 Python 端拋 TypeError（500）、SQL 端靜默為 false
    stock_quantity = Column(Integer, nullable=False, default=0, server_default=text("0"))
    category = Column(String(100), index=True)
    image_url = Column(String(500))
    is_active = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    seller_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    
    seller = relationship("User", back_populates="products")
    order_items = relationship("OrderItem", back_populates="product")
    cart_items = relationship("CartItem", back_populates="product")

    # ---- 可購買判斷：唯一定義 -------------------------------------------------
    # hybrid：同一個函式本體，在 Python 物件上回傳 bool，在類別上（Product.is_purchasable）回傳 SQL 條件。
    # 購物車顯示、加入 / 改數量檢查、結帳取出購物車（SQL）、結帳鎖定後檢查、扣庫存（SQL）都用這裡，
    # 新增條件（例如賣家停權、限時販售）只改這裡，五個地方同時生效。
    # 規則：本體只能用 == & | ~ 與比較運算子（Python 的 and / or / not 無法轉成 SQL）；
    # 需要 join 其他表的條件，要另寫 .expression（相關子查詢）並補上一致性測試。

    @hybrid_property
    def is_purchasable(self):
        """商品層級：目前可以被購買。不符合時結帳略過該商品、保留在購物車。"""
        return self.is_active == True  # noqa: E712  （SQL: products.is_active = true）

    @hybrid_method
    def can_fulfill(self, quantity):
        """數量層級：可購買，且庫存足夠出貨 quantity 件。quantity 可以是數字或 SQL 欄位。"""
        return self.is_purchasable & (self.stock_quantity >= quantity)

    def unavailable_reason(self, quantity: int) -> Optional[str]:
        """不能以 quantity 件結帳的原因；可結帳時回傳 None。"""
        if not self.is_purchasable:
            return UNAVAILABLE_INACTIVE
        if not self.can_fulfill(quantity):
            return UNAVAILABLE_INSUFFICIENT_STOCK
        return None

    __table_args__ = (
        # 最後一道防線：庫存不可為負（扣減邏輯見 ProductRepository.decrease_stock_bulk）
        CheckConstraint("stock_quantity >= 0", name="ck_products_stock_non_negative"),
        # 價格必須為正：API schema 之外的寫入（批次匯入、手動 SQL、其他服務）也受約束
        CheckConstraint("price > 0", name="ck_products_price_positive"),
        # ILIKE '%kw%' 無法使用 B-tree，改用 pg_trgm GIN index（需 pg_trgm extension）
        Index("ix_products_name_trgm", "name",
              postgresql_using="gin", postgresql_ops={"name": "gin_trgm_ops"}),
        Index("ix_products_description_trgm", "description",
              postgresql_using="gin", postgresql_ops={"description": "gin_trgm_ops"}),
    )
