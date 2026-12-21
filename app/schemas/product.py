from pydantic import BaseModel, field_validator
from pydantic_core import to_json
from typing import Any, Iterable, Optional, Sequence
from decimal import Decimal


def _check_price(v: Optional[Decimal]) -> Optional[Decimal]:
    if v is not None and v <= 0:
        raise ValueError('價格必須大於 0')
    return v


def _check_stock(v: Optional[int]) -> Optional[int]:
    if v is not None and v < 0:
        raise ValueError('庫存不可為負數')
    return v


class ProductBase(BaseModel):
    """
    商品共用欄位。

    輸入驗證（價格 > 0、庫存 >= 0）只放在 ProductCreate / ProductUpdate：
    回應 schema（Product）若也套用，DB 中任何一筆不合規的舊資料都會讓讀取該商品永遠回 500
    （實測：價格為 0 的商品每次 GET 都是 ResponseValidationError）。資料正確性由 DB CHECK 約束保證。
    """
    name: str
    description: Optional[str] = None
    price: Decimal
    stock_quantity: int = 0
    category: Optional[str] = None
    image_url: Optional[str] = None


class ProductCreate(ProductBase):
    @field_validator('price')
    @classmethod
    def validate_price(cls, v):
        return _check_price(v)

    @field_validator('stock_quantity')
    @classmethod
    def validate_stock(cls, v):
        return _check_stock(v)


class ProductUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    price: Optional[Decimal] = None
    stock_quantity: Optional[int] = None
    category: Optional[str] = None
    image_url: Optional[str] = None
    is_active: Optional[bool] = None

    # 只送要改的欄位；這些欄位在 DB 是 NOT NULL，明確送 null 回 422。
    # 原本會先寫入 NULL 再在回應驗證時 500（碰巧 rollback），價格 / 名稱則是 DB 拒絕後 500
    @field_validator('name', 'price', 'stock_quantity', 'is_active')
    @classmethod
    def reject_null(cls, v):
        if v is None:
            raise ValueError('不可為 null；不修改請省略此欄位')
        return v

    # 原本更新時完全不檢查，可把價格改為 0 或負數
    @field_validator('price')
    @classmethod
    def validate_price(cls, v):
        return _check_price(v)

    @field_validator('stock_quantity')
    @classmethod
    def validate_stock(cls, v):
        return _check_stock(v)


class ProductInDB(ProductBase):
    id: int
    seller_id: int
    is_active: bool
    
    class Config:
        from_attributes = True


class Product(ProductInDB):
    pass


# ---- 讀取熱路徑：Core rows 直接產生 JSON ----------------------------------------
# 商品詳情 / 列表 / 搜尋以 Core 只取這些欄位（順序同 Product schema），不建 ORM 物件、不跑 Pydantic 驗證，
# 以 pydantic_core.to_json 直接序列化：輸出與 Product.model_validate(obj).model_dump_json() 逐位元組相同
# （Decimal 為字串、中文不轉義），CPU 約省 0.2–0.5 ms / 請求（報告 §7.31）。
# 資料正確性由 DB 約束保證（NOT NULL、CHECK price > 0、stock >= 0），所以略過回應驗證是安全的。
PRODUCT_FIELDS: tuple = tuple(Product.model_fields)


def product_json(row: Sequence[Any]) -> bytes:
    """row：依 PRODUCT_FIELDS 順序的欄位值。"""
    return to_json(dict(zip(PRODUCT_FIELDS, row)))


def products_json(rows: Iterable[Sequence[Any]]) -> bytes:
    return to_json([dict(zip(PRODUCT_FIELDS, row)) for row in rows])
