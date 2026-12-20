from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, Numeric, text
from sqlalchemy.orm import relationship

from app.models.base import BaseModel


class FlashSale(BaseModel):
    """
    秒殺活動（app/services/flash_sale.py）。

    庫存模型：建立活動時從商品庫存「預留」quota 件（products.stock_quantity -= quota），
    搶購與建立訂單都不再碰商品那一列，熱門商品不會被所有搶購交易排隊鎖住。
    - sold：已成立的秒殺訂單數。由 worker 以 `sold + n <= quota` 條件更新，DB 層保證不超賣。
    - 活動結束後結算（finalized_at）：沒賣出的 quota - sold 件還回商品庫存（returned_quantity）。
    - 秒殺訂單取消 / 逾時：與一般訂單相同，歸還到商品庫存（不再放回活動）。
    因此恆有 quota = sold + returned_quantity，商品庫存的總帳不變。
    """
    __tablename__ = "flash_sales"

    product_id = Column(Integer, ForeignKey("products.id"), nullable=False, index=True)
    seller_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    price = Column(Numeric(10, 2), nullable=False)
    quota = Column(Integer, nullable=False)
    sold = Column(Integer, nullable=False, default=0, server_default=text("0"))
    starts_at = Column(DateTime(timezone=True), nullable=False)
    ends_at = Column(DateTime(timezone=True), nullable=False)
    finalized_at = Column(DateTime(timezone=True), nullable=True)
    returned_quantity = Column(Integer, nullable=True)

    product = relationship("Product")

    __table_args__ = (
        CheckConstraint("quota > 0", name="ck_flash_sales_quota_positive"),
        CheckConstraint("sold >= 0 AND sold <= quota", name="ck_flash_sales_sold_within_quota"),
        CheckConstraint("price > 0", name="ck_flash_sales_price_positive"),
        CheckConstraint("ends_at > starts_at", name="ck_flash_sales_window"),
        # 結算掃描：WHERE finalized_at IS NULL AND ends_at < …（部分索引只含未結算的活動）
        Index("ix_flash_sales_unfinalized_ends_at", "ends_at", postgresql_where=text("finalized_at IS NULL")),
    )
