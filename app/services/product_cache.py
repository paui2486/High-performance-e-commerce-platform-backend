"""
商品讀取快取（cache-aside，存在快取 Redis，allkeys-lru）。

商品詳情與列表是流量最大的讀取，而且 app CPU（DB 查詢 + ORM + pydantic 序列化）才是瓶頸，
所以快取存的是「已序列化好的 JSON bytes」，命中時直接回傳，連 pydantic 都不用跑。

一致性規則（快取只用於「瀏覽」，購物車與結帳一律以 DB 為準，見 Product.can_fulfill）：
- 詳情 product:{id}：TTL PRODUCT_CACHE_TTL（加 ±20% jitter 避免同時過期）。
  寫入後主動失效：賣家建立 / 更新 / 下架、下單扣庫存、取消與逾時取消歸還庫存，
  都會在 commit「之後」刪除對應 key（mark_products_changed + invalidate_marked）。
  commit 前刪除會被併發讀取以舊資料回填；commit 後刪除仍有極小的回填競態（讀到舊資料的請求
  在刪除後才寫回），由 TTL 兜底，最多舊 PRODUCT_CACHE_TTL 秒。
- 不存在 / 已下架的商品以 NEGATIVE 標記快取 PRODUCT_NEGATIVE_TTL 秒，避免隨機 id 打穿到 DB。
- 列表 plist:…：只快取非搜尋查詢，TTL PRODUCT_LIST_CACHE_TTL，不主動失效
  （列表上的價格 / 庫存最多舊這麼久；分頁 key 組合多，逐一失效不划算）。
- 同一個 worker 內同一個 key 同時未命中只查一次 DB（singleflight），熱門商品過期 / 被失效的瞬間
  不會有上百個請求同時打 DB（cache stampede）。
- Redis 故障一律降級為直接查 DB（fail-open）：快取不是正確性的一部分。
"""
import asyncio
import base64
import hashlib
import logging
import random
from typing import Awaitable, Callable, Iterable, Optional, Tuple

from redis.exceptions import RedisError
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import redis_cache_client
from app.observability.metrics import PRODUCT_CACHE, REDIS_ERRORS

logger = logging.getLogger(__name__)

PRODUCT_KEY = "product:{}"
LIST_KEY_PREFIX = "plist:"
NEGATIVE = b"-"          # 「此商品不存在或已下架」標記（合法 JSON 不會是這個值）
_SEP = b"\n"             # 列表快取值：<next_cursor>\n<json body>
_CHANGED_KEY = "product_cache_changed_ids"  # AsyncSession.info 中待失效的商品 id

_settings = get_settings()
_inflight: dict = {}


def _ttl(base: int) -> int:
    return max(1, int(base * random.uniform(0.8, 1.2)))


async def _singleflight(key: str, loader: Callable[[], Awaitable]):
    """同一個 key 同時只有一個 loader 在跑，其他等待者共用結果（也共用例外）。"""
    fut = _inflight.get(key)
    if fut is not None:
        return await asyncio.shield(fut)
    fut = asyncio.get_running_loop().create_future()
    _inflight[key] = fut
    try:
        result = await loader()
    except BaseException as exc:
        fut.set_exception(exc)
        # 沒有其他等待者時避免「Future exception was never retrieved」警告
        fut.exception()
        raise
    else:
        fut.set_result(result)
        return result
    finally:
        _inflight.pop(key, None)


async def _cache_get(key: str, kind: str) -> Optional[bytes]:
    try:
        value = await redis_cache_client.get(key)
    except RedisError as exc:
        REDIS_ERRORS.labels("product_cache").inc()
        PRODUCT_CACHE.labels(kind, "error").inc()
        logger.warning("Product cache read failed, falling back to DB: %s", exc)
        return None
    # 共用的快取 client 設了 decode_responses=True（使用者快取要 str），讀回來是 str，轉回 bytes 再比對 / 回傳
    return value.encode() if isinstance(value, str) else value


async def _cache_set(key: str, value: bytes, ttl: int) -> None:
    try:
        await redis_cache_client.set(key, value, ex=ttl)
    except RedisError as exc:
        REDIS_ERRORS.labels("product_cache").inc()
        logger.warning("Product cache write failed: %s", exc)


# ---- 詳情 ------------------------------------------------------------------

async def get_product_json(
    product_id: int, loader: Callable[[], Awaitable[Optional[bytes]]]
) -> Tuple[Optional[bytes], str]:
    """
    回傳 (商品 JSON bytes 或 None 表示 404, "HIT" | "MISS")。
    loader 查 DB 並回傳序列化後的 bytes；商品不存在或已下架時回傳 None。
    """
    if not _settings.PRODUCT_CACHE_ENABLED:
        return await loader(), "BYPASS"
    key = PRODUCT_KEY.format(product_id)
    cached = await _cache_get(key, "detail")
    if cached is not None:
        if cached == NEGATIVE:
            PRODUCT_CACHE.labels("detail", "negative_hit").inc()
            return None, "HIT"
        PRODUCT_CACHE.labels("detail", "hit").inc()
        return cached, "HIT"

    async def load_and_fill():
        body = await loader()
        if body is None:
            await _cache_set(key, NEGATIVE, _settings.PRODUCT_NEGATIVE_TTL)
        else:
            await _cache_set(key, body, _ttl(_settings.PRODUCT_CACHE_TTL))
        return body

    PRODUCT_CACHE.labels("detail", "miss").inc()
    return await _singleflight(key, load_and_fill), "MISS"


def mark_products_changed(db: AsyncSession, product_ids: Iterable[int]) -> None:
    """記下這個交易改動了哪些商品；commit 成功後由 invalidate_marked 刪除它們的快取。"""
    db.info.setdefault(_CHANGED_KEY, set()).update(product_ids)


async def invalidate_marked(db: AsyncSession) -> None:
    """commit 之後呼叫。刪除失敗只記錄（TTL 兜底），不讓已 commit 的請求變成錯誤。"""
    ids = db.info.pop(_CHANGED_KEY, None)
    if ids:
        await invalidate_products(ids)


@event.listens_for(Session, "after_rollback")
def _discard_marked_on_rollback(session: Session) -> None:
    """交易 rollback（例如下單 idempotency 併發重送時先 rollback 再查既有訂單）：改動沒生效，不需要失效。"""
    session.info.pop(_CHANGED_KEY, None)


async def invalidate_products(product_ids: Iterable[int]) -> None:
    keys = [PRODUCT_KEY.format(pid) for pid in sorted(set(product_ids))]
    if not keys or not _settings.PRODUCT_CACHE_ENABLED:
        return
    try:
        await redis_cache_client.delete(*keys)
        PRODUCT_CACHE.labels("detail", "invalidated").inc(len(keys))
    except RedisError as exc:
        REDIS_ERRORS.labels("product_cache_invalidate").inc()
        logger.error("Product cache invalidation failed (stale for up to %ss): %s",
                     _settings.PRODUCT_CACHE_TTL, exc, extra={"fields": {"product_ids": sorted(set(product_ids))[:50]}})


# ---- 列表 ------------------------------------------------------------------

def list_cache_key(*, cursor: Optional[str], skip: int, limit: int, category: Optional[str]) -> str:
    raw = f"c={cursor or ''}|s={skip}|l={limit}|cat={category or ''}".encode()
    # 分類名稱是使用者輸入：雜湊後當 key，長度固定、不受特殊字元影響
    return LIST_KEY_PREFIX + hashlib.blake2b(raw, digest_size=16).hexdigest()


async def get_list_json(
    key: str, loader: Callable[[], Awaitable[Tuple[bytes, Optional[str]]]]
) -> Tuple[bytes, Optional[str], str]:
    """回傳 (JSON bytes, next_cursor, "HIT" | "MISS")。loader 回傳 (JSON bytes, next_cursor)。"""
    if not _settings.PRODUCT_CACHE_ENABLED:
        body, nxt = await loader()
        return body, nxt, "BYPASS"
    cached = await _cache_get(key, "list")
    if cached is not None:
        head, _, body = cached.partition(_SEP)
        PRODUCT_CACHE.labels("list", "hit").inc()
        return body, (head.decode() or None), "HIT"

    async def load_and_fill():
        body, nxt = await loader()
        await _cache_set(key, (nxt or "").encode() + _SEP + body, _ttl(_settings.PRODUCT_LIST_CACHE_TTL))
        return body, nxt

    PRODUCT_CACHE.labels("list", "miss").inc()
    body, nxt = await _singleflight(key, load_and_fill)
    return body, nxt, "MISS"


# ---- keyset cursor ---------------------------------------------------------

def encode_cursor(last_id: int) -> str:
    """不透明的 cursor：client 只能原樣帶回，不應解析（之後改排序鍵不會破壞相容性）。"""
    return base64.urlsafe_b64encode(f"id:{last_id}".encode()).rstrip(b"=").decode()


def decode_cursor(cursor: str) -> int:
    """解析 cursor，格式錯誤丟 ValueError。"""
    if len(cursor) > 64:
        raise ValueError("cursor too long")
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    except Exception as exc:
        raise ValueError("malformed cursor") from exc
    prefix, _, value = raw.partition(":")
    if prefix != "id" or not value.isdigit():
        raise ValueError("malformed cursor")
    last_id = int(value)
    if last_id > 2**63 - 1:
        raise ValueError("cursor out of range")
    return last_id
