from typing import List, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from app.dependencies.auth import get_current_user, require_seller
from app.routing import CommitBeforeResponseRoute
from app.database import get_write_db
from app.db_errors import is_db_unavailable
from app.db_replica import primary_read, replica_read, stale_read
from app.repositories.product import product_repo
from app.schemas.product import Product, ProductCreate, ProductUpdate, product_json, products_json
from app.schemas.user import User
from app.services.product_cache import (
    decode_cursor, encode_cursor, get_list_json, get_product_json, list_cache_key, mark_products_changed,
)

router = APIRouter(prefix="/products", tags=["商品"], route_class=CommitBeforeResponseRoute)




def _next_link(request: Request, cursor: str) -> str:
    """RFC 8288 Link header：下一頁的相對 URL（保留原本的查詢條件，換掉 cursor、移除 skip）。"""
    params = [(k, v) for k, v in request.query_params.multi_items() if k not in ("cursor", "skip")]
    params.append(("cursor", cursor))
    return f'<{request.url.path}?{urlencode(params)}>; rel="next"'


@router.get(
    "/",
    response_model=List[Product],
    responses={200: {"headers": {
        "X-Next-Cursor": {"description": "下一頁的 cursor；沒有下一頁時不送", "schema": {"type": "string"}},
        "Link": {"description": 'RFC 8288 下一頁連結（rel="next"）', "schema": {"type": "string"}},
        "X-Cache": {"description": "HIT / MISS（非搜尋查詢會快取）", "schema": {"type": "string"}},
    }}},
)
async def get_products(
    request: Request,
    cursor: Optional[str] = Query(
        default=None, max_length=64,
        description="keyset 分頁：帶入上一頁回應的 X-Next-Cursor。成本與頁深無關，建議取代 skip。",
    ),
    skip: int = Query(
        default=0, ge=0, le=10_000, deprecated=True,
        description="OFFSET 分頁（相容保留）：頁越深越慢，上限 10,000，更深請用 cursor。",
    ),
    limit: int = Query(default=20, ge=1, le=100),
    category: Optional[str] = Query(default=None, max_length=100),
    search: Optional[str] = Query(default=None, max_length=100),
):
    """
    取得商品列表（分頁、分類過濾、搜尋），依 id 遞增排序。

    資料可能落後最多 PRODUCT_LIST_CACHE_TTL + REPLICA_MAX_LAG_SECONDS 秒（快取 + 唯讀副本）；
    購物車與結帳一律以主庫為準。

    分頁：第一頁不帶 cursor；回應若有 X-Next-Cursor（與 Link rel="next"），帶入它取下一頁，
    沒有該 header 表示已到最後一頁。cursor 與 skip 不可同時使用。
    """
    after_id = None
    if cursor is not None:
        if skip:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Use either cursor or skip, not both")
        try:
            after_id = decode_cursor(cursor)
        except ValueError:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid cursor")

    async def query(conn: AsyncConnection):
        # Core 取 rows 直接產生 JSON（不建 ORM 物件、不經 session），見 app/schemas/product.py
        rows = await product_repo.list_active_rows(
            conn, skip=skip, limit=limit, category=category, search=search, after_id=after_id
        )
        nxt = encode_cursor(rows[-1].id) if len(rows) == limit else None
        return products_json(rows), nxt

    async def load():
        # 列表可容忍落後（本來就有不主動失效的快取）：走唯讀副本，副本不可用時自動改查主庫
        return await replica_read(query)

    if search:
        # 搜尋字串組合無限，命中率低，不快取
        body, nxt = await load()
        cache_status = "BYPASS"
    else:
        key = list_cache_key(cursor=cursor, skip=skip, limit=limit, category=category)
        body, nxt, cache_status = await get_list_json(key, load)

    headers = {"X-Cache": cache_status}
    if nxt:
        headers["X-Next-Cursor"] = nxt
        headers["Link"] = _next_link(request, nxt)
    return Response(content=body, media_type="application/json", headers=headers)


@router.get("/{product_id}", response_model=Product, responses={404: {"description": "商品不存在或已下架"}})
async def get_product(product_id: int = Path(ge=1, le=2**63 - 1)):
    """
    取得單一商品詳情（快取，見 app/services/product_cache.py）。

    刻意查主庫而不是副本：寫入後會主動刪快取，刪除後的回填若讀到落後的副本，舊資料會被寫回快取留到 TTL。
    只在快取未命中時才取 DB 連線（不再以 dependency 為每個請求建立 session），
    以 Core 取 row 直接產生 JSON，輸出與 Product schema 序列化逐位元組相同（報告 §7.31）。
    """
    async def query(conn):
        row = await product_repo.get_active_row(conn, product_id)
        return product_json(row) if row is not None else None

    try:
        body, cache_status = await get_product_json(product_id, lambda: primary_read(query))
    except Exception as exc:
        if not is_db_unavailable(exc):
            raise
        # 主庫中斷：由副本回應，但不寫入快取（理由同上）
        body, cache_status = await stale_read(query, exc), "STALE"
    if body is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found",
            headers={"X-Cache": cache_status},
        )
    return Response(content=body, media_type="application/json", headers={"X-Cache": cache_status})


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
    # 這個 id 先前若被查過，可能有 404 的負快取
    mark_products_changed(db, [product.id])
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
    mark_products_changed(db, [product_id])  # commit 後由 CommitBeforeResponseRoute 刪除快取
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
    mark_products_changed(db, [product_id])
    return {"message": "Product deleted successfully"}
