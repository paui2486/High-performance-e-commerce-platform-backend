"""
秒殺（flash sale）。

問題：一般結帳要鎖住商品列（SELECT … FOR UPDATE）才能安全扣庫存。上千人同時搶同一個商品時，
所有交易排隊等同一個列鎖：實測 5,000 人搶 1,000 件，賣完要 16 秒，沒搶到的人 p95 要 17 秒才知道，
約 70% 的請求因 DB 連線池耗盡而 503，整段時間佔滿 DB 連線，連帶拖慢其他 API（報告 §7.24）。

架構（三段，各自只做一件事）：

  1. 搶購（API，POST /flash-sales/{id}/purchase）—— 只碰 Redis，不碰 DB
     一個 Lua script 原子完成：檢查時間窗、每人限購一件、名額 > 0 → 扣名額、記錄買家、
     寫入 Redis Stream（fs:stream）。回 202 + reservation_id。
     名額只有 quota 個，所以最多 quota 個請求會進到下一段；其餘幾毫秒內就得到 410 / 409。
     售完之後，同一個 worker 在 FLASH_SOLD_OUT_CACHE_SECONDS 內直接回 410，連 Redis 都不問。

  2. 建單（flash_sale_worker，app/jobs/flash_sale_worker.py）—— 批次寫 DB
     以 consumer group 讀取 stream，每批（最多 FLASH_WORKER_BATCH_SIZE 筆）一筆交易：
       UPDATE flash_sales SET sold = sold + n WHERE … AND sold + n <= quota   （DB 層保證不超賣）
       INSERT checkouts / orders / order_items                                （各一條多列 INSERT）
     不碰商品列：建立活動時已從商品庫存預留 quota 件（見 app/models/flash_sale.py）。
     commit 後把結果寫回 Redis（fs:res:<id>），client 以 GET /flash-sales/reservations/{id} 輪詢。

  0. 開賣前預熱（order_expirer 每輪順便執行，prewarm_flash_sales）
     買家可在開賣前登記關注（POST /flash-sales/{id}/subscribe）。開賣前 FLASH_PREWARM_LEAD_SECONDS 內，
     把這些買家的使用者資料分批從 DB 載入快取 Redis：開賣瞬間的認證全部命中快取，不會上千人同時查 DB。

  3. 結算（order_expirer 每輪順便執行）
     活動結束 FLASH_FINALIZE_GRACE_SECONDS 後、且該活動已沒有處理中的搶購（fs:<id>:inflight = 0），
     把沒賣出的 quota - sold 件還回商品庫存。

一致性：
- Redis 名額只決定「誰有資格進入建單」，DB 才是帳本：sold 有 CHECK (sold <= quota)，
  訂單有唯一索引 (flash_sale_id, buyer_id)。Redis 與 DB 不一致時只會少賣（名額放回），不會超賣或一人多單。
- worker 處理一半掛掉：entry 尚未 ack，重啟後重新處理；checkout.idempotency_key = "fs-<reservation_id>"
  讓重複處理同一筆只會回報既有訂單，不會再建一次。
- 建單失敗（活動已結算等）時把名額與買家資格放回 Redis，讓別人可以再搶。
- 秒殺訂單成立後與一般訂單相同：付款、逾時取消、買家取消都走原本的流程；取消時庫存歸還到商品
  （不放回活動）。

Redis key（狀態 Redis：noeviction + AOF，ACL 前綴 fs:*）：
  fs:<id>:meta      hash：start / end（毫秒）。存在 = 活動已就緒
  fs:<id>:stock     剩餘名額
  fs:<id>:buyers    set：已搶到的買家
  fs:<id>:inflight  已搶到、worker 尚未處理完的數量（結算前必須為 0）
  fs:<id>:subs      set：登記關注的買家（開賣前預熱用）
  fs:<id>:warmed    已預熱（值為人數；存在就不再預熱）
  fs:stream         待建單的搶購（所有活動共用一個 stream）
  fs:res:<rid>      搶購結果：pending:<user> / confirmed:<user>:<order>:<checkout> / failed:<user>:<reason>
"""
import logging
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, Iterable, List, Optional, Tuple

from fastapi import HTTPException, status
from opentelemetry import trace
from redis.exceptions import RedisError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import redis_client
from app.dependencies.auth import cache_users
from app.models.flash_sale import FlashSale
from app.models.order import Checkout, Order
from app.models.product import Product
from app.models.user import UserRole
from app.observability.metrics import FLASH_ORDERS, FLASH_PURCHASES, REDIS_ERRORS
from app.observability.tracing import inject_traceparent
from app.repositories.order import order_repo
from app.repositories.product import product_repo
from app.repositories.user import user_repo
from app.schemas.flash_sale import FlashPurchase, FlashSaleCreate, FlashSaleStatus, FlashSubscription, Reservation
from app.schemas.flash_sale import FlashSale as FlashSaleSchema
from app.schemas.user import AuthUser as UserSchema
from app.services.product_cache import invalidate_marked, mark_products_changed

logger = logging.getLogger(__name__)

STREAM = "fs:stream"
GROUP = "fs-workers"
CHECKOUT_KEY_PREFIX = "fs-"


def key(sale_id: int, part: str) -> str:
    return f"fs:{sale_id}:{part}"


def res_key(rid: str) -> str:
    return f"fs:res:{rid}"


# 回傳 {code, 剩餘名額}。code：1 取得名額、-1 售完、-2 已搶過、-3 活動不存在 / 未就緒、-4 未開始、-5 已結束
# 時間以 Redis TIME 判斷：所有 API worker 看到同一個時鐘，不受各容器時鐘誤差影響
PURCHASE_LUA = """
local w = redis.call('HMGET', KEYS[1], 'start', 'end')
if not w[1] then return {-3, 0} end
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
if now < tonumber(w[1]) then return {-4, 0} end
if now >= tonumber(w[2]) then return {-5, 0} end
if redis.call('SISMEMBER', KEYS[3], ARGV[1]) == 1 then return {-2, 0} end
local stock = tonumber(redis.call('GET', KEYS[2]) or '0')
if stock <= 0 then return {-1, 0} end
stock = redis.call('DECR', KEYS[2])
redis.call('SADD', KEYS[3], ARGV[1])
redis.call('INCR', KEYS[4])
redis.call('XADD', KEYS[5], '*', 'rid', ARGV[3], 'user', ARGV[1], 'sale', ARGV[2], 'addr', ARGV[4], 'notes', ARGV[5],
           'tp', ARGV[7])
redis.call('SET', KEYS[6], 'pending:' .. ARGV[1], 'EX', ARGV[6])
return {1, stock}
"""
_purchase_script = redis_client.register_script(PURCHASE_LUA)

# 本 worker 已知售完的活動 → 到期時間（monotonic）
_sold_out_until: Dict[int, float] = {}
# 活動資料（不會變的欄位）的本地快取：活動頁在開賣前後被大量重新整理
_sale_cache: Dict[int, Tuple[float, FlashSale]] = {}
_SALE_CACHE_SECONDS = 2.0


def _http(code: int, detail: str) -> HTTPException:
    return HTTPException(status_code=code, detail=detail)


def _redis_unavailable(exc: Exception) -> HTTPException:
    REDIS_ERRORS.labels("flash_sale").inc()
    logger.warning("Flash sale Redis error: %s", exc)
    return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                         detail="Flash sale temporarily unavailable, please retry",
                         headers={"Retry-After": "1"})


_PURCHASE_ERRORS = {
    -1: ("sold_out", status.HTTP_410_GONE, "Sold out"),
    -2: ("duplicate", status.HTTP_409_CONFLICT, "Already purchased in this flash sale"),
    -3: ("not_found", status.HTTP_404_NOT_FOUND, "Flash sale not found"),
    -4: ("not_started", status.HTTP_409_CONFLICT, "Flash sale has not started"),
    -5: ("ended", status.HTTP_410_GONE, "Flash sale has ended"),
}


def _epoch_ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


async def init_sale_keys(redis, sale_id: int, quota: int, starts_at: datetime, ends_at: datetime) -> None:
    # meta 最後寫：它存在才代表活動就緒（Lua 以 meta 判斷），寫到一半失敗也不會開放搶購
    async with redis.pipeline(transaction=False) as pipe:
        pipe.set(key(sale_id, "stock"), quota)
        pipe.hset(key(sale_id, "meta"), mapping={"start": _epoch_ms(starts_at), "end": _epoch_ms(ends_at)})
        await pipe.execute()


async def end_seller_sales(db: AsyncSession, seller_id: int) -> List[int]:
    """
    提前結束賣家所有未結束的活動（帳號不再能販售時），回傳活動 id。沒賣出的名額由既有的結算流程還回庫存。
    Redis 在 commit 前更新：失敗就整筆 rollback（503），不會出現「DB 已結束、仍能搶購」。
    """
    now = datetime.now(timezone.utc)
    started = now - timedelta(seconds=1)      # 尚未開賣的活動也要滿足 ends_at > starts_at
    rows = (await db.execute(
        update(FlashSale).where(FlashSale.seller_id == seller_id, FlashSale.finalized_at.is_(None), FlashSale.ends_at > now)
        .values(ends_at=now, starts_at=func.least(FlashSale.starts_at, started))
        .returning(FlashSale.id, FlashSale.starts_at)
        .execution_options(synchronize_session=False)
    )).all()
    if rows:
        try:
            async with redis_client.pipeline(transaction=False) as pipe:
                for sale_id, starts_at in rows:
                    pipe.hset(key(sale_id, "meta"), mapping={"start": _epoch_ms(starts_at), "end": _epoch_ms(now)})
                await pipe.execute()
        except RedisError as exc:
            raise _redis_unavailable(exc)
    return sorted(r.id for r in rows)


async def get_inflight(redis, sale_id: int) -> int:
    return int(await redis.get(key(sale_id, "inflight")) or 0)


async def expire_sale_keys(redis, sale_id: int, seconds: int = 86400) -> None:
    # 活動 key 保留一段時間供查詢 / 排查後自動刪除（buyers set 可能很大）
    async with redis.pipeline(transaction=False) as pipe:
        for part in ("meta", "stock", "buyers", "inflight", "subs", "warmed"):
            pipe.expire(key(sale_id, part), seconds)
        await pipe.execute()


class FlashSaleService:
    # ---- 建立活動 -------------------------------------------------------------
    @staticmethod
    async def create_sale(db: AsyncSession, user, data: FlashSaleCreate) -> FlashSale:
        """
        賣家（自己的商品）或管理員建立活動：從商品庫存預留 quota 件，並初始化 Redis。
        Redis 在 commit 前初始化：Redis 失敗就整筆 rollback（503），不會出現「DB 有活動、Redis 沒有名額」。
        反過來（Redis 已初始化、commit 失敗）只會留下一組沒有對應活動的 key：搶到的人會在建單時失敗並放回名額。
        """
        settings = get_settings()
        now = datetime.now(timezone.utc)
        if data.ends_at <= now:
            raise _http(status.HTTP_400_BAD_REQUEST, "ends_at must be in the future")
        if data.ends_at - data.starts_at > timedelta(hours=settings.FLASH_SALE_MAX_DURATION_HOURS):
            raise _http(status.HTTP_400_BAD_REQUEST,
                        f"Flash sale cannot last longer than {settings.FLASH_SALE_MAX_DURATION_HOURS} hours")
        if data.quota > settings.FLASH_SALE_MAX_QUOTA:
            raise _http(status.HTTP_400_BAD_REQUEST, f"quota cannot exceed {settings.FLASH_SALE_MAX_QUOTA}")

        # 與購物車 / 結帳共用同一個可購買判斷（上架中、庫存足夠預留 quota 件）
        conditions = [Product.id == data.product_id, Product.can_fulfill(data.quota)]
        if user.role != UserRole.ADMIN:
            conditions.append(Product.seller_id == user.id)
        # 預留庫存：一條條件式 UPDATE，與一般結帳的扣庫存互斥（同一列鎖），不會預留到已被買走的庫存
        row = (await db.execute(
            update(Product).where(*conditions)
            .values(stock_quantity=Product.stock_quantity - data.quota)
            .returning(Product.seller_id)
            .execution_options(synchronize_session=False)
        )).first()
        if row is None:
            product = await db.get(Product, data.product_id)
            if product is None or (user.role != UserRole.ADMIN and product.seller_id != user.id):
                raise _http(status.HTTP_404_NOT_FOUND, "Product not found")
            if not product.is_purchasable:
                raise _http(status.HTTP_400_BAD_REQUEST, "Product is not available")
            raise _http(status.HTTP_400_BAD_REQUEST,
                        f"Insufficient stock: {product.stock_quantity} available, quota {data.quota}")

        sale = FlashSale(product_id=data.product_id, seller_id=row.seller_id,
                         price=Decimal(data.price).quantize(Decimal("0.01")),
                         quota=data.quota, sold=0, starts_at=data.starts_at, ends_at=data.ends_at)
        db.add(sale)
        await db.flush()
        mark_products_changed(db, [data.product_id])
        try:
            await init_sale_keys(redis_client, sale.id, data.quota, data.starts_at, data.ends_at)
        except RedisError as exc:
            raise _redis_unavailable(exc)
        logger.info("flash sale created", extra={"fields": {
            "flash_sale_id": sale.id, "product_id": data.product_id, "quota": data.quota}})
        return sale

    # ---- 查詢活動 -------------------------------------------------------------
    @staticmethod
    async def _get_sale(db: AsyncSession, sale_id: int) -> FlashSale:
        cached = _sale_cache.get(sale_id)
        if cached and cached[0] > time.monotonic():
            return cached[1]
        sale = (await db.execute(select(FlashSale).where(FlashSale.id == sale_id))).scalar_one_or_none()
        if sale is None:
            raise _http(status.HTTP_404_NOT_FOUND, "Flash sale not found")
        _sale_cache[sale_id] = (time.monotonic() + _SALE_CACHE_SECONDS, sale)
        return sale

    @staticmethod
    async def get_sale_status(db: AsyncSession, sale_id: int) -> FlashSaleStatus:
        sale = await FlashSaleService._get_sale(db, sale_id)
        now = datetime.now(timezone.utc)
        state = "scheduled" if now < sale.starts_at else ("active" if now < sale.ends_at else "ended")
        remaining = 0
        if state != "ended":
            try:
                remaining = max(0, int(await redis_client.get(key(sale_id, "stock")) or 0))
            except RedisError as exc:
                raise _redis_unavailable(exc)
        return FlashSaleStatus(**FlashSaleSchema.model_validate(sale).model_dump(),
                               remaining=remaining, state=state)

    # ---- 登記關注（開賣前預熱用）---------------------------------------------------
    @staticmethod
    async def subscribe(db: AsyncSession, sale_id: int, user: UserSchema) -> FlashSubscription:
        """
        買家登記關注活動（重複登記沒有副作用）。開賣前由 order_expirer 把登記的買家載入使用者快取。
        已進入預熱時段（或已開賣）才登記的人，預熱已跑過，這裡直接把自己寫進快取（user 是剛認證完的資料）。
        """
        settings = get_settings()
        sale = await FlashSaleService._get_sale(db, sale_id)
        now = datetime.now(timezone.utc)
        if now >= sale.ends_at:
            raise _http(status.HTTP_410_GONE, "Flash sale has ended")
        subs = key(sale_id, "subs")
        try:
            async with redis_client.pipeline(transaction=False) as pipe:
                pipe.sadd(subs, user.id)
                # 活動結束一天後自動刪除（結算時也會設定，這裡是活動被放棄、沒有結算時的保險）
                pipe.expire(subs, int((sale.ends_at - now).total_seconds()) + 86400)
                await pipe.execute()
        except RedisError as exc:
            raise _redis_unavailable(exc)

        prewarm_ttl = _prewarm_ttl(sale, now, settings)
        if prewarm_ttl is not None:
            try:
                await cache_users([user], prewarm_ttl)
            except RedisError as exc:     # 只影響效能（開賣時查 DB），不影響登記
                REDIS_ERRORS.labels("user_cache").inc()
                logger.warning("Flash sale late prewarm failed: %s", exc)
        return FlashSubscription(flash_sale_id=sale_id, subscribed=True)

    # ---- 搶購 ----------------------------------------------------------------
    @staticmethod
    async def purchase(sale_id: int, user_id: int, body: FlashPurchase) -> str:
        """取得名額時回傳 reservation_id（訂單由 worker 非同步建立），否則拋 HTTPException。"""
        settings = get_settings()
        until = _sold_out_until.get(sale_id)
        if until is not None:
            if until > time.monotonic():
                FLASH_PURCHASES.labels("sold_out_cached").inc()
                raise _http(status.HTTP_410_GONE, "Sold out")
            _sold_out_until.pop(sale_id, None)

        rid = uuid.uuid4().hex
        keys = [key(sale_id, "meta"), key(sale_id, "stock"), key(sale_id, "buyers"),
                key(sale_id, "inflight"), STREAM, res_key(rid)]
        # tp：搶購請求的 traceparent，worker 的批次 span 以 span link 連回來（app/observability/tracing.py）
        args = [user_id, sale_id, rid, body.shipping_address, body.notes or "",
                settings.FLASH_RESERVATION_TTL_SECONDS, inject_traceparent()]
        try:
            code, remaining = await _purchase_script(keys=keys, args=args)
        except RedisError as exc:
            raise _redis_unavailable(exc)
        code, remaining = int(code), int(remaining)
        if code == 1:
            FLASH_PURCHASES.labels("accepted").inc()
            span = trace.get_current_span()
            if span.is_recording():
                span.set_attribute("flash_sale.reservation_id", rid)
            if remaining <= 0:
                _sold_out_until[sale_id] = time.monotonic() + settings.FLASH_SOLD_OUT_CACHE_SECONDS
            return rid
        outcome, http_status, detail = _PURCHASE_ERRORS[code]
        FLASH_PURCHASES.labels(outcome).inc()
        if code == -1:
            _sold_out_until[sale_id] = time.monotonic() + settings.FLASH_SOLD_OUT_CACHE_SECONDS
        raise _http(http_status, detail)

    @staticmethod
    async def get_reservation(rid: str, user_id: int) -> Reservation:
        try:
            value = await redis_client.get(res_key(rid))
        except RedisError as exc:
            raise _redis_unavailable(exc)
        parts = value.split(":") if value else []
        # 不是自己的與不存在一律 404（reservation_id 是隨機值，仍不洩漏他人的搶購結果）
        if len(parts) < 2 or parts[1] != str(user_id):
            raise _http(status.HTTP_404_NOT_FOUND, "Reservation not found")
        if parts[0] == "confirmed":
            return Reservation(reservation_id=rid, status="confirmed",
                               order_id=int(parts[2]), checkout_id=int(parts[3]))
        if parts[0] == "failed":
            return Reservation(reservation_id=rid, status="failed", reason=parts[2] if len(parts) > 2 else None)
        return Reservation(reservation_id=rid, status="pending")


flash_sale_service = FlashSaleService()


# ---- worker：批次建單 ----------------------------------------------------------

@dataclass(frozen=True)
class Entry:
    entry_id: str
    rid: str
    user_id: int
    sale_id: int
    address: str
    notes: Optional[str]


def parse_entry(entry_id: str, fields: dict) -> Optional[Entry]:
    try:
        return Entry(entry_id=entry_id, rid=fields["rid"], user_id=int(fields["user"]),
                     sale_id=int(fields["sale"]), address=fields["addr"], notes=fields.get("notes") or None)
    except (KeyError, ValueError, TypeError, AttributeError):   # 欄位缺漏，或 entry 內容已被刪除（None）
        return None


# 處理結果：("confirmed" | "duplicate", order_id, checkout_id) 或 ("failed", reason)
Result = Tuple


async def _process_sale(db: AsyncSession, sale_id: int, entries: List[Entry]) -> Dict[str, Result]:
    """一場活動的一批搶購：去重 → 條件式更新 sold → 批次建單。呼叫端負責 commit。"""
    sale = (await db.execute(select(FlashSale).where(FlashSale.id == sale_id))).scalar_one_or_none()
    if sale is None:
        return {e.rid: ("failed", "sale_not_found") for e in entries}
    product = await db.get(Product, sale.product_id)

    out: Dict[str, Result] = {}
    first_by_user: Dict[int, Entry] = {}
    for e in entries:
        if e.user_id in first_by_user:
            if first_by_user[e.user_id].rid != e.rid:
                out[e.rid] = ("failed", "duplicate")   # 同一人兩個名額（放回後重搶又遇到舊的重送），只成立一個
            continue
        first_by_user[e.user_id] = e

    # 已有訂單：checkout.idempotency_key 是同一個 reservation → 重複投遞（worker 曾在 commit 後掛掉），回報既有訂單；
    # 否則是同一個買家的另一個名額，不成立並放回
    existing = (await db.execute(
        select(Order.buyer_id, Order.id, Order.checkout_id, Checkout.idempotency_key)
        .join(Checkout, Checkout.id == Order.checkout_id)
        .where(Order.flash_sale_id == sale_id, Order.buyer_id.in_(list(first_by_user)))
    )).all()
    for buyer_id, order_id, checkout_id, idem in existing:
        e = first_by_user.pop(buyer_id)
        out[e.rid] = (("duplicate", order_id, checkout_id) if idem == CHECKOUT_KEY_PREFIX + e.rid
                      else ("failed", "duplicate"))

    new = list(first_by_user.values())
    if not new:
        return out
    claimed = (await db.execute(
        update(FlashSale)
        .where(FlashSale.id == sale_id, FlashSale.finalized_at.is_(None),
               FlashSale.sold + len(new) <= FlashSale.quota)
        .values(sold=FlashSale.sold + len(new))
        .returning(FlashSale.sold)
        .execution_options(synchronize_session=False)
    )).first()
    if claimed is None:
        # Redis 名額 = quota，正常不會發生；只有活動已結算（worker 延遲超過結算緩衝）或資料被手動改過
        logger.error("flash sale cannot take %d more orders (finalized or over quota)", len(new),
                     extra={"fields": {"flash_sale_id": sale_id}})
        for e in new:
            out[e.rid] = ("failed", "sale_closed")
        return out
    created = await order_repo.create_flash_orders(db, sale, product, new, CHECKOUT_KEY_PREFIX)
    for e in new:
        order_id, checkout_id = created[e.user_id]
        out[e.rid] = ("confirmed", order_id, checkout_id)
    return out


async def process_entries(session_factory, redis, raw: Iterable[Tuple[str, dict]]) -> Counter:
    """
    處理一批 stream entry 並回報結果。DB 失敗時例外往上拋、什麼都不 ack（下一輪重新處理）。
    回傳各結果的數量。
    """
    settings = get_settings()
    entries, bad_ids = [], []
    for entry_id, fields in raw:
        e = parse_entry(entry_id, fields)
        if e is None:
            bad_ids.append(entry_id)
        else:
            entries.append(e)
    if bad_ids:
        logger.error("dropping malformed flash sale stream entries: %s", bad_ids[:10])

    by_sale: Dict[int, List[Entry]] = defaultdict(list)
    for e in entries:
        by_sale[e.sale_id].append(e)

    results: Dict[str, Result] = {}
    # 所有活動同一筆交易：一批一次 commit。不同活動的 sold 列互不衝突
    async with session_factory() as db:
        try:
            for sale_id in sorted(by_sale):
                results.update(await _process_sale(db, sale_id, by_sale[sale_id]))
            await db.commit()
        except BaseException:
            await db.rollback()
            raise

    ttl = settings.FLASH_RESERVATION_TTL_SECONDS
    counts = Counter()
    # commit 之後才回報與 ack：在這之前掛掉，entry 會被重新處理，靠 idempotency_key 去重
    async with redis.pipeline(transaction=False) as pipe:
        for e in entries:
            r = results.get(e.rid)
            if r is None:        # 同一批內重複投遞的同一筆：結果已由第一筆回報
                continue
            counts[r[0]] += 1
            if r[0] in ("confirmed", "duplicate"):
                pipe.set(res_key(e.rid), f"confirmed:{e.user_id}:{r[1]}:{r[2]}", ex=ttl)
            else:
                pipe.set(res_key(e.rid), f"failed:{e.user_id}:{r[1]}", ex=ttl)
                # 放回名額與買家資格，讓別人（或他本人）可以再搶
                pipe.srem(key(e.sale_id, "buyers"), e.user_id)
                pipe.incr(key(e.sale_id, "stock"))
            pipe.decr(key(e.sale_id, "inflight"))
        ids = [e.entry_id for e in entries] + bad_ids
        if ids:
            pipe.xack(STREAM, GROUP, *ids)
            pipe.xdel(STREAM, *ids)    # 處理完就刪除：stream 長度 = 尚未處理的搶購數（backlog）
        await pipe.execute()
    for outcome, n in counts.items():
        FLASH_ORDERS.labels(outcome).inc(n)
    return counts


# ---- 結算 --------------------------------------------------------------------

def _prewarm_ttl(sale: FlashSale, now: datetime, settings) -> Optional[int]:
    """
    在預熱時段內（開賣前 LEAD 秒 ~ 開賣後 HOLD 秒）回傳預熱快取的 TTL（保留到開賣後 HOLD 秒）；否則 None。
    """
    until_start = (sale.starts_at - now).total_seconds()
    if now >= sale.ends_at or not -settings.FLASH_PREWARM_HOLD_SECONDS < until_start <= settings.FLASH_PREWARM_LEAD_SECONDS:
        return None
    return int(until_start + settings.FLASH_PREWARM_HOLD_SECONDS)


_PREWARM_CHUNK = 1000


async def prewarm_flash_sales(session_factory, redis=None, now: Optional[datetime] = None) -> int:
    """
    開賣前預熱：即將開賣（FLASH_PREWARM_LEAD_SECONDS 內）且尚未預熱的活動，把登記關注的買家
    從 DB 分批載入使用者快取（每批 1,000 人：一條 SELECT … WHERE id IN (…) 加一個 Redis pipeline）。
    停用的帳號不寫入（認證時照常查 DB 後拒絕）。回傳預熱的人數。

    每場只預熱一次（fs:<id>:warmed）；中途失敗不設標記，下一輪重來（SET 覆寫沒有副作用）。
    多個 expirer 同時執行只會重複寫入同樣的資料。
    """
    settings = get_settings()
    redis = redis or redis_client
    now = now or datetime.now(timezone.utc)
    async with session_factory() as db:
        sales = (await db.execute(
            select(FlashSale).where(
                FlashSale.finalized_at.is_(None),
                FlashSale.starts_at <= now + timedelta(seconds=settings.FLASH_PREWARM_LEAD_SECONDS),
                FlashSale.starts_at > now - timedelta(seconds=settings.FLASH_PREWARM_HOLD_SECONDS),
                FlashSale.ends_at > now,
            ).order_by(FlashSale.starts_at)
        )).scalars().all()

    total = 0
    for sale in sales:
        ttl = _prewarm_ttl(sale, now, settings)
        if ttl is None or await redis.exists(key(sale.id, "warmed")):
            continue
        started = time.monotonic()
        ids: List[int] = []
        async for member in redis.sscan_iter(key(sale.id, "subs"), count=_PREWARM_CHUNK):
            ids.append(int(member))
            if len(ids) >= settings.FLASH_PREWARM_MAX_USERS:
                break
        warmed = 0
        for i in range(0, len(ids), _PREWARM_CHUNK):
            chunk = ids[i:i + _PREWARM_CHUNK]
            async with session_factory() as db:
                users = [UserSchema.model_validate(r) for r in await user_repo.get_active_many(db, chunk)]
            warmed += await cache_users(users, ttl)
        await redis.set(key(sale.id, "warmed"), warmed, ex=ttl)
        total += warmed
        logger.info("flash sale users prewarmed", extra={"fields": {
            "flash_sale_id": sale.id, "subscribers": len(ids), "warmed": warmed, "ttl_seconds": ttl,
            "starts_in_seconds": round((sale.starts_at - now).total_seconds(), 1),
            "ms": round((time.monotonic() - started) * 1000, 1)}})
    return total


async def finalize_ended_sales(session_factory, redis, grace_seconds: int) -> int:
    """
    活動結束 grace_seconds 之後結算：沒賣出的 quota - sold 件還回商品庫存。
    還有處理中的搶購（inflight > 0）時不結算，等下一輪；Redis 不可用時本輪跳過。回傳結算的活動數。
    """
    async with session_factory() as db:
        ids = (await db.execute(
            select(FlashSale.id)
            .where(FlashSale.finalized_at.is_(None),
                   FlashSale.ends_at < func.now() - timedelta(seconds=grace_seconds))
            .order_by(FlashSale.ends_at).limit(100)
        )).scalars().all()
    done = 0
    for sale_id in ids:
        try:
            inflight = await get_inflight(redis, sale_id)
        except RedisError as exc:
            logger.warning("Skipping flash sale finalization, Redis unavailable: %s", exc)
            break
        if inflight > 0:
            logger.warning("flash sale ended but %d reservations are still being processed", inflight,
                           extra={"fields": {"flash_sale_id": sale_id}})
            continue
        async with session_factory() as db:
            try:
                row = (await db.execute(
                    update(FlashSale)
                    .where(FlashSale.id == sale_id, FlashSale.finalized_at.is_(None))
                    .values(finalized_at=func.now(), returned_quantity=FlashSale.quota - FlashSale.sold)
                    .returning(FlashSale.product_id, FlashSale.quota, FlashSale.sold, FlashSale.returned_quantity)
                    .execution_options(synchronize_session=False)
                )).first()
                if row is None:      # 另一個 expirer 已結算
                    await db.rollback()
                    continue
                if row.returned_quantity:
                    await product_repo.increase_stock_bulk(db, {row.product_id: row.returned_quantity})
                await db.commit()
            except BaseException:
                await db.rollback()
                raise
            await invalidate_marked(db)
        done += 1
        logger.info("flash sale finalized", extra={"fields": {
            "flash_sale_id": sale_id, "quota": row.quota, "sold": row.sold, "returned": row.returned_quantity}})
        try:
            await expire_sale_keys(redis, sale_id)
        except RedisError as exc:
            logger.warning("Could not set expiry on flash sale keys: %s", exc)
    return done


async def count_unfinalized_overdue(db: AsyncSession, seconds: int) -> int:
    """結束超過 seconds 秒仍未結算的活動數（告警用：處理中的搶購卡住）。"""
    return (await db.execute(
        select(func.count()).select_from(FlashSale)
        .where(FlashSale.finalized_at.is_(None), FlashSale.ends_at < func.now() - timedelta(seconds=seconds))
    )).scalar_one()
