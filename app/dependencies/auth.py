"""
認證相關的 FastAPI dependency（全專案唯一版本）。

- 驗證 JWT 簽章、到期時間與 token 類型（純 CPU，不查 DB）
- 檢查 Redis 黑名單（登出、refresh token 輪替後的舊 token）
- 使用者資料快取於「快取 Redis」（TTL USER_CACHE_TTL 秒），快取未命中才查 DB
- 黑名單存在「狀態 Redis」（noeviction），不會因記憶體壓力被淘汰
- 使用者資料另有每個 worker 的記憶體 L1 快取（USER_LOCAL_CACHE_TTL 秒，預設 5）：命中時每個已登入請求
  只需一條 Redis 指令（黑名單 EXISTS）。黑名單與快取同一台 Redis 時，L1 未命中以一個 pipeline 送出兩條指令
- 管理員停用帳號 / 改角色、使用者改密碼 / 登出所有裝置時，在狀態 Redis 放一個標記（mark_user_changed）。黑名單檢查的 EXISTS 同時查這個 key，
  有標記就略過所有快取直接查 DB：所有 worker 立即生效，平常不增加 Redis 指令
- token 帶有發出時的 users.token_version（ver）；改密碼、登出所有裝置、停用帳號時 +1，先前發出的 token 全部失效
- refresh token 以 SET NX 原子「消耗」：同一個 refresh token 並發使用時只有一個請求換得到新 token

Redis 故障策略：
- 黑名單查詢失敗 → fail-closed（503），寧可暫時無法使用，也不放行可能已登出的 token
- 黑名單寫入失敗（例如狀態 Redis 記憶體已滿而拒絕寫入）→ 503，登出 / refresh 不會假裝成功
- 使用者快取讀寫失敗 → 退回查 DB，僅記錄 log
"""
import hashlib
import logging
import time
from typing import Iterable, Optional, Sequence, Tuple

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError
from redis.exceptions import RedisError

from app.config import get_settings
from app.database import ReadSessionLocal, redis_cache_client, redis_client
from app.models.user import UserRole
from app.observability import context as request_context
from app.observability.metrics import AUTH_USER_LOOKUP, REDIS_ERRORS, REDIS_WAIT_UNACKED
from app.repositories.user import user_repo
from app.schemas.user import AuthUser as User
from app.utils.security import decode_token

logger = logging.getLogger(__name__)

bearer = HTTPBearer()

USER_CACHE_TTL = 60  # 秒；停用帳號、變更角色由 mark_user_changed 立即生效，不受這個 TTL 影響
# 例外：秒殺開賣前預熱的買家以較長 TTL 寫入（cache_users，見 config.FLASH_PREWARM_HOLD_SECONDS）
_USER_CACHE_KEY = "user:{}"
_BLACKLIST_KEY = "bl:{}"
_USER_CHANGED_KEY = "bl:user:{}"      # 帳號剛變更（停用、改角色、改密碼、登出所有裝置）：不可使用快取的使用者資料


def _credentials_exception(detail: str = "Could not validate credentials") -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def _token_id(payload: dict, token: str) -> str:
    """黑名單 key 用的 token 識別碼：優先使用 jti，舊版無 jti 的 token 以雜湊代替。"""
    return payload.get("jti") or hashlib.sha256(token.encode()).hexdigest()


def decode_and_check_type(token: str, expected_type: str) -> dict:
    payload = decode_token(token)
    if payload is None or payload.get("type") != expected_type or payload.get("sub") is None:
        raise _credentials_exception()
    return payload


def _auth_unavailable(detail: str = "Authentication service temporarily unavailable") -> HTTPException:
    return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail)


def _blacklist_failed(exc: Exception) -> HTTPException:
    REDIS_ERRORS.labels("token_blacklist").inc()
    logger.error("Token blacklist lookup failed: %s", exc)
    return _auth_unavailable()


def _user_cache_read_failed(exc: Exception) -> None:
    REDIS_ERRORS.labels("user_cache").inc()
    logger.warning("User cache read failed, falling back to DB: %s", exc)


async def is_token_revoked(payload: dict, token: str) -> bool:
    try:
        return bool(await redis_client.exists(_BLACKLIST_KEY.format(_token_id(payload, token))))
    except RedisError as exc:
        raise _blacklist_failed(exc)


async def _check_token(payload: dict, token: str, user_id) -> Tuple[bool, bool]:
    """(token 是否已註銷, 使用者是否剛變更)。平常兩者皆否，只需要一條 EXISTS。"""
    try:
        found = await redis_client.exists(_BLACKLIST_KEY.format(_token_id(payload, token)), _USER_CHANGED_KEY.format(user_id))
    except RedisError as exc:
        raise _blacklist_failed(exc)
    if not found:
        return False, False
    return await is_token_revoked(payload, token), True      # 分辨是哪一個；多查一次 DB 沒有壞處


def _user_changed_ttl() -> int:
    """比變更之前寫入的任何使用者快取都活得久（一般快取，以及秒殺預熱的較長 TTL）。"""
    settings = get_settings()
    return 60 + int(max(USER_CACHE_TTL, settings.USER_LOCAL_CACHE_TTL,
                        settings.FLASH_PREWARM_LEAD_SECONDS + settings.FLASH_PREWARM_HOLD_SECONDS))


async def mark_user_changed(user_id: int) -> None:
    """
    在 commit 變更「之前」呼叫：之後這個使用者的請求都直接查 DB。寫入失敗時拋 503，呼叫端不可 commit。
    commit 後失敗的話標記只是多餘的，過期即消失。
    """
    try:
        _, acked = await _write_blacklist([(_USER_CHANGED_KEY.format(user_id), _user_changed_ttl())])
    except RedisError as exc:
        REDIS_ERRORS.labels("user_changed").inc()
        logger.error("Marking user as changed failed: %s", exc)
        raise _auth_unavailable("Authentication service temporarily unavailable, please retry")
    if not acked:
        REDIS_WAIT_UNACKED.labels("user_changed").inc()
        logger.error("User change marker not acknowledged by enough replicas")
        raise _auth_unavailable("Authentication service temporarily unavailable, please retry")


def _revocation_ttl(payload: dict) -> int:
    """黑名單保留到 token 原本的到期時間（之後 JWT 本身就失效，不必再保留）。"""
    return int(payload.get("exp", 0) - time.time())


async def _write_blacklist(entries: Sequence[Tuple[str, int]], **options) -> Tuple[list, bool]:
    """
    寫入黑名單，回傳（各條 SET 的結果, 是否有足夠的副本確認）。

    WAIT 必須和 SET 在同一條連線上送出（它等的是「這條連線」先前的寫入），所以放在同一個 pipeline；
    也不能用 MULTI（transaction 內的 WAIT 不會等待，直接回目前的確認數）。
    """
    settings = get_settings()
    replicas = settings.REDIS_WAIT_REPLICAS
    if not replicas and len(entries) == 1:
        (key, ttl), = entries
        return [await redis_client.set(key, "1", ex=ttl, **options)], True
    pipe = redis_client.pipeline(transaction=False)
    for key, ttl in entries:
        pipe.set(key, "1", ex=ttl, **options)
    if replicas:
        pipe.wait(replicas, settings.REDIS_WAIT_TIMEOUT_MS)
    results = await pipe.execute()
    if not replicas:
        return results, True
    return results[:-1], int(results[-1]) >= replicas


async def revoke_tokens(tokens: Sequence[Tuple[dict, str]]) -> None:
    """把一或多個 token 列入黑名單，一次 Redis 來回（登出時 access + refresh token 一起註銷）。"""
    entries = [(_BLACKLIST_KEY.format(_token_id(p, t)), _revocation_ttl(p)) for p, t in tokens]
    entries = [(key, ttl) for key, ttl in entries if ttl > 0]
    if not entries:
        return
    try:
        # 任一條失敗即拋出
        acked = (await _write_blacklist(entries))[1]
    except RedisError as exc:
        # 寫不進黑名單 = token 仍然有效。必須讓呼叫端失敗（登出回 503、refresh 不發新 token），
        # 不能回 200 讓使用者以為已經登出。
        REDIS_ERRORS.labels("token_blacklist").inc()
        logger.error("Token revocation failed: %s", exc)
        raise _auth_unavailable("Authentication service temporarily unavailable, please retry")
    if not acked:
        # 主節點此刻掛掉的話這次登出會遺失。登出是冪等的，請使用者重試，不回報尚未確實生效的登出
        REDIS_WAIT_UNACKED.labels("revoke").inc()
        logger.error("Token revocation not acknowledged by enough replicas")
        raise _auth_unavailable("Authentication service temporarily unavailable, please retry")


async def revoke_token(payload: dict, token: str) -> None:
    await revoke_tokens([(payload, token)])


async def consume_token(payload: dict, token: str) -> bool:
    """
    一次性使用 token（refresh token 輪替）：以 SET NX 同時「檢查是否已註銷」與「註銷」。
    回傳 True 表示這次是第一次使用；False 表示已被使用或已登出。

    原本先 EXISTS 再 SET 是兩次來回，且兩個並發的 refresh 會同時通過檢查、各自換到一組新 token，
    被竊取的 refresh token 就能與合法使用者並存。SET NX 由 Redis 保證只有一個請求成功。
    """
    ttl = _revocation_ttl(payload)
    if ttl <= 0:
        return False
    try:
        key = _BLACKLIST_KEY.format(_token_id(payload, token))
        (first_use,), acked = await _write_blacklist([(key, ttl)], nx=True)
    except RedisError as exc:
        REDIS_ERRORS.labels("token_blacklist").inc()
        logger.error("Token revocation failed: %s", exc)
        raise _auth_unavailable("Authentication service temporarily unavailable, please retry")
    if first_use and not acked:
        # 與登出不同，這裡只記錄、照常發新 token：舊 token 已在主節點註銷，回 503 的話重試必定得到 401、
        # 使用者被迫重新登入。風險只剩「主節點在複寫完成前掛掉」時舊 token 能再用一次
        REDIS_WAIT_UNACKED.labels("consume").inc()
        logger.warning("Refresh token consumption not acknowledged by enough replicas")
    return bool(first_use)


def token_version(payload: dict) -> int:
    """token 發出時的 users.token_version；加入版本之前發出的 token 沒有這個欄位，視為 0。"""
    return payload.get("ver", 0)


def _parse_cached_user(cached: Optional[str]) -> Optional[User]:
    if not cached:
        return None
    try:
        return User.model_validate_json(cached)
    except ValidationError:         # 舊版 app 寫入的格式（沒有 token_version）：視為未命中
        return None


async def _read_user_cache(key: str) -> Optional[str]:
    try:
        return await redis_cache_client.get(key)
    except RedisError as exc:
        _user_cache_read_failed(exc)
        return None


# ---- 使用者資料：worker 記憶體 L1 快取 --------------------------------------------------------
# 為什麼不是「兩台 Redis 並行查詢」：容器內 Redis 的網路來回只有數十 µs，每條指令的成本幾乎全是
# redis-py 在 client 端的 CPU（實測約 50 µs）。並行只在閒置時省下延遲，負載下反而多了 task 的開銷
# （A/B：/auth/me 吞吐 -9%）。直接省掉指令才有效：L1 命中時連快取 Redis 都不用問。
#
# 回傳的 User 物件會被同一個 worker 的多個請求共用：呼叫端不可修改它。
_local_users: dict = {}   # user_id(str) -> (expires_at, User)；dict 保持插入順序，滿了先淘汰最舊的


def _local_get(user_id) -> Optional[User]:
    entry = _local_users.get(str(user_id))
    if entry is None:
        return None
    if entry[0] < time.monotonic():
        _local_users.pop(str(user_id), None)
        return None
    return entry[1]


def _local_put(user: User) -> None:
    settings = get_settings()
    if settings.USER_LOCAL_CACHE_TTL <= 0:
        return
    key = str(user.id)
    _local_users.pop(key, None)
    while len(_local_users) >= settings.USER_LOCAL_CACHE_MAX:
        _local_users.pop(next(iter(_local_users)))
    _local_users[key] = (time.monotonic() + settings.USER_LOCAL_CACHE_TTL, user)


async def _auth_lookup(payload: dict, token: str, user_id) -> Tuple[bool, bool, Optional[str]]:
    """
    黑名單與快取在同一台 Redis（未設定 REDIS_CACHE_HOST）時：EXISTS + GET 放進同一個 pipeline，
    一次來回（實測 client CPU 101 → 56 µs）。故障策略不變：黑名單失敗 → 503；快取失敗 → None（查 DB）。
    """
    pipe = redis_client.pipeline(transaction=False)
    pipe.exists(_BLACKLIST_KEY.format(_token_id(payload, token)), _USER_CHANGED_KEY.format(user_id))
    pipe.get(_USER_CACHE_KEY.format(user_id))
    try:
        found, cached = await pipe.execute(raise_on_error=False)
    except RedisError as exc:      # 連線層級失敗：兩條都沒有結果
        raise _blacklist_failed(exc)
    if isinstance(found, Exception):
        raise _blacklist_failed(found)
    if isinstance(cached, Exception):
        _user_cache_read_failed(cached)
        cached = None
    if found:
        return await is_token_revoked(payload, token), True, None
    return False, False, cached


async def _load_user_from_db(user_id, *, cache: bool = True) -> Optional[User]:
    # 只在快取未命中時取用連線，且查完立即歸還，不佔用到請求結束
    async with ReadSessionLocal() as db:
        db_user = await user_repo.get(db, id=user_id)
        if db_user is None:
            return None
        user = User.model_validate(db_user)
    if not cache:
        return user

    try:
        await redis_cache_client.set(_USER_CACHE_KEY.format(user_id), user.model_dump_json(), ex=USER_CACHE_TTL)
    except RedisError as exc:
        REDIS_ERRORS.labels("user_cache").inc()
        logger.warning("User cache write failed: %s", exc)
    return user


async def cache_users(users: Iterable[User], ttl: int) -> int:
    """
    以指定 TTL 把使用者寫入快取 Redis（秒殺預熱）。與 _load_user_from_db 回填的格式相同，
    get_current_user 讀到的就是一般的快取命中。一個 pipeline 送出；失敗時拋 RedisError，由呼叫端決定如何處理。
    """
    users = list(users)
    if not users:
        return 0
    async with redis_cache_client.pipeline(transaction=False) as pipe:
        for user in users:
            pipe.set(_USER_CACHE_KEY.format(user.id), user.model_dump_json(), ex=max(1, int(ttl)))
        await pipe.execute()
    return len(users)


async def load_user(user_id: int, *, fresh: bool = False) -> Optional[User]:
    """先讀 Redis 快取，未命中再查 DB 並回填。fresh=True 直接查 DB。"""
    if fresh:
        return await _load_user_from_db(user_id, cache=False)
    cached = _parse_cached_user(await _read_user_cache(_USER_CACHE_KEY.format(user_id)))
    if cached is not None:
        return cached
    return await _load_user_from_db(user_id)


async def invalidate_user_cache(user_id: int) -> None:
    """
    變更使用者資料後呼叫。快取 Redis 與本 worker 的 L1 立即失效；其他 worker 的 L1 最多再保留
    USER_LOCAL_CACHE_TTL 秒。必須立即生效的變更（停用、改角色、改密碼、登出所有裝置）另外要在 commit 前呼叫 mark_user_changed。
    """
    _local_users.pop(str(user_id), None)
    await redis_cache_client.delete(_USER_CACHE_KEY.format(user_id))


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer),
) -> User:
    token = credentials.credentials
    payload = decode_and_check_type(token, "access")

    user_id = payload["sub"]
    user = _local_get(user_id)

    if user is None and redis_cache_client is redis_client:
        revoked, changed, cached = await _auth_lookup(payload, token, user_id)   # 同一台：一個 pipeline
    else:
        # 黑名單每次都查（登出必須立即生效）；使用者資料 L1 命中時不再問 Redis
        revoked, changed = await _check_token(payload, token, user_id)
        cached = None
    if revoked:
        raise _credentials_exception()

    if changed:
        AUTH_USER_LOOKUP.labels("db").inc()
        user = await _load_user_from_db(user_id, cache=False)
    elif user is not None:
        AUTH_USER_LOOKUP.labels("local").inc()
    else:
        if cached is None and redis_cache_client is not redis_client:
            cached = await _read_user_cache(_USER_CACHE_KEY.format(user_id))
        user = _parse_cached_user(cached)
        if user is not None:
            AUTH_USER_LOOKUP.labels("redis").inc()
        else:
            AUTH_USER_LOOKUP.labels("db").inc()
            user = await _load_user_from_db(user_id)
        if user is not None:
            _local_put(user)

    if user is not None and token_version(payload) > user.token_version:
        # 版本只會增加，token 比快取新代表快取是舊的：以 DB 為準，不誤擋剛登入的使用者
        AUTH_USER_LOOKUP.labels("db").inc()
        user = await _load_user_from_db(user_id)
        if user is not None:
            _local_put(user)

    if user is None or not user.is_active or token_version(payload) != user.token_version:
        raise _credentials_exception()
    request_context.set_user_id(user.id)  # 讓 access log / 錯誤 log 帶上 user_id
    return user


def require_role(*roles: UserRole):
    async def checker(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Insufficient permissions",
            )
        return current_user

    return checker


require_seller = require_role(UserRole.SELLER)
require_admin = require_role(UserRole.ADMIN)
require_seller_or_admin = require_role(UserRole.SELLER, UserRole.ADMIN)
