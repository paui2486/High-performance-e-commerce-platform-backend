from sqlalchemy import Column, String, Text, Numeric, Integer, Boolean, ForeignKey, Index, CheckConstraint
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
    seller_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    
    seller = relationship("User", back_populates="products")
    order_items = relationship("OrderItem", back_populates="product")
    cart_items = relationship("CartItem", back_populates="product")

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
