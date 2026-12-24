"""
應用層限流（第二層）。第一層是 nginx 的 per-IP 限流，擋洪水流量；
這一層只套在「昂貴或可被濫用」的端點，用業務語意的 key（帳號、使用者）限制。

演算法：GCRA（Generic Cell Rate Algorithm，等同漏桶），以一支 Lua script 在 Redis 內原子執行：
- 每個 key 只存一個數字 TAT（theoretical arrival time），O(1) 記憶體
- 一次 EVALSHA 一個來回；沒有固定視窗在邊界瞬間放行 2 倍流量的問題
- 時間取 Redis 的 TIME，多台 app 時鐘不一致也不影響

Redis 故障策略：fail-open（放行並記錄 redis_errors_total{component="rate_limit"}）。
限流是保護措施，不該因為 Redis 抖動讓登入、下單全部失敗；nginx 層仍然有 per-IP 限流兜底。
"""
import hashlib
import ipaddress
import logging
import math
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional

from fastapi import Depends, HTTPException, Request, status
from redis.exceptions import RedisError

from app.config import get_settings
from app.database import redis_client
from app.dependencies.auth import get_current_user
from app.observability.metrics import RATE_LIMITED, REDIS_ERRORS
from app.schemas.user import User

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RateLimit:
    name: str
    limit: int      # 每個 period 允許的請求數（長期平均速率）
    period: float   # 秒
    burst: int      # 允許瞬間連發的請求數

    @property
    def interval_ms(self) -> float:
        return self.period * 1000.0 / self.limit


# 只限制「昂貴」或「可被濫用」的端點；一般瀏覽（商品列表、詳情、搜尋）交給 nginx per-IP 限流。
LOGIN_PER_IP = RateLimit("login_ip", limit=20, period=60, burst=10)            # bcrypt 約 240 ms CPU / 次
REGISTER_PER_IP = RateLimit("register_ip", limit=10, period=3600, burst=5)     # 防大量註冊假帳號
REFRESH_PER_IP = RateLimit("refresh_ip", limit=30, period=60, burst=10)
# 每次最多兩個 bcrypt；同時限制以偷來的 token 猜目前的密碼
PASSWORD_CHANGE_PER_USER = RateLimit("password_change_user", limit=5, period=15 * 60, burst=5)
ORDER_CREATE_PER_USER = RateLimit("order_create_user", limit=10, period=60, burst=5)  # 防惡意下單囤庫存
ORDER_PAY_PER_USER = RateLimit("order_pay_user", limit=20, period=60, burst=10)

# 單一帳號登入失敗次數上限（不分來源 IP，擋分散式暴力破解 / credential stuffing）
LOGIN_MAX_FAILURES = 5
LOGIN_FAILURE_WINDOW = 15 * 60  # 秒

_GCRA_LUA = """
local interval = tonumber(ARGV[1])
local tolerance = tonumber(ARGV[2])
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local tat = tonumber(redis.call('GET', KEYS[1]))
if not tat or tat < now then tat = now end
local new_tat = tat + interval
local allow_at = new_tat - tolerance
if allow_at > now then
  return {0, math.ceil(allow_at - now)}
end
redis.call('SET', KEYS[1], string.format('%.0f', new_tat), 'PX', math.ceil(new_tat - now))
return {1, 0}
"""
_gcra = redis_client.register_script(_GCRA_LUA)


@lru_cache()
def _exempt_networks():
    raw = get_settings().RATE_LIMIT_EXEMPT_CIDRS
    return tuple(ipaddress.ip_network(c.strip(), strict=False) for c in raw.split(",") if c.strip())


def client_ip(request: Request) -> str:
    # request.client 已由 uvicorn --proxy-headers 依 X-Forwarded-For 改寫成真實來源 IP；
    # nginx 以 $remote_addr「覆寫」該 header（不是附加），client 無法偽造。
    return request.client.host if request.client else "unknown"


def is_exempt(ip: str) -> bool:
    networks = _exempt_networks()
    if not networks:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in net for net in networks)


def _too_many(detail: str, retry_after_s: float) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=detail,
        headers={"Retry-After": str(max(1, math.ceil(retry_after_s)))},
    )


async def hit(rule: RateLimit, key: str) -> Optional[float]:
    """消耗一次額度。允許時回傳 None，拒絕時回傳需等待的秒數。Redis 故障時放行。"""
    try:
        allowed, retry_ms = await _gcra(
            keys=[f"rl:{rule.name}:{key}"],
            args=[rule.interval_ms, rule.interval_ms * rule.burst],
        )
    except RedisError as exc:
        REDIS_ERRORS.labels("rate_limit").inc()
        logger.warning("Rate limiter unavailable, allowing request: %s", exc)
        return None
    if allowed:
        return None
    return int(retry_ms) / 1000.0


async def enforce(rule: RateLimit, key: str) -> None:
    retry_after = await hit(rule, key)
    if retry_after is not None:
        RATE_LIMITED.labels(rule.name).inc()
        raise _too_many("Too many requests, please retry later", retry_after)


def limit_per_ip(rule: RateLimit):
    async def dependency(request: Request) -> None:
        if not get_settings().RATE_LIMIT_ENABLED:
            return
        ip = client_ip(request)
        if is_exempt(ip):
            return
        await enforce(rule, ip)

    return Depends(dependency)


def limit_per_user(rule: RateLimit):
    # 依賴 get_current_user：FastAPI 在同一請求內會快取 dependency 結果，不會重複驗證 token
    async def dependency(request: Request, current_user: User = Depends(get_current_user)) -> None:
        if not get_settings().RATE_LIMIT_ENABLED:
            return
        # 豁免來源（壓測機、內部批次）對所有規則都豁免，不只 per-IP 規則
        if is_exempt(client_ip(request)):
            return
        await enforce(rule, str(current_user.id))

    return Depends(dependency)


# ---- 登入失敗計數（per account） --------------------------------------------

def _login_failure_key(identifier: str) -> str:
    # 以雜湊當 key：不在 Redis 留下明文帳號；不論帳號是否存在都計數，避免藉此探測帳號是否存在
    digest = hashlib.sha256(identifier.strip().lower().encode()).hexdigest()[:32]
    return f"rl:login_fail:{digest}"


async def check_login_allowed(identifier: str) -> None:
    """失敗次數已達上限就直接 429，不做 bcrypt 比對（同時省下約 240 ms 的 CPU）。"""
    if not get_settings().RATE_LIMIT_ENABLED:
        return
    key = _login_failure_key(identifier)
    try:
        pipe = redis_client.pipeline(transaction=False)
        pipe.get(key)
        pipe.ttl(key)
        failures, ttl = await pipe.execute()
    except RedisError as exc:
        REDIS_ERRORS.labels("rate_limit").inc()
        logger.warning("Login failure counter unavailable, allowing request: %s", exc)
        return
    if failures is not None and int(failures) >= LOGIN_MAX_FAILURES:
        RATE_LIMITED.labels("login_account").inc()
        raise _too_many(
            "Too many failed login attempts for this account, please retry later",
            ttl if ttl and ttl > 0 else LOGIN_FAILURE_WINDOW,
        )


async def record_login_failure(identifier: str) -> None:
    if not get_settings().RATE_LIMIT_ENABLED:
        return
    key = _login_failure_key(identifier)
    try:
        pipe = redis_client.pipeline(transaction=False)
        pipe.incr(key)
        pipe.expire(key, LOGIN_FAILURE_WINDOW, nx=True)  # 視窗從第一次失敗起算，不因持續嘗試而延長
        await pipe.execute()
    except RedisError as exc:
        REDIS_ERRORS.labels("rate_limit").inc()
        logger.warning("Failed to record login failure: %s", exc)


async def clear_login_failures(identifier: str) -> None:
    if not get_settings().RATE_LIMIT_ENABLED:
        return
    try:
        await redis_client.delete(_login_failure_key(identifier))
    except RedisError as exc:
        REDIS_ERRORS.labels("rate_limit").inc()
        logger.warning("Failed to clear login failures: %s", exc)
