"""
Redis circuit breaker。

問題：Redis「卡住」（網路分割、主機過載、慢指令阻塞）時，每條指令都要等滿 REDIS_SOCKET_TIMEOUT（0.5 s）
才失敗。登入一次要呼叫 Redis 3 次（per-IP 限流、帳號失敗計數查詢、清除 / 記錄失敗），等於每個登入多卡 1.5 s；
每個已登入請求的黑名單查詢也要等 0.5 s 才回 503。請求在 app 內堆積、佔住 DB 連線與 worker，
Redis 一個元件的故障被放大成整站變慢。

做法：每個 Redis client 一個 breaker（每個 worker 各自計算）。
- CLOSED：正常呼叫。連續 REDIS_BREAKER_FAILURE_THRESHOLD 次「連線層」失敗（連不上、逾時）→ OPEN。
- OPEN：不碰 Redis，直接丟 CircuitOpenError（ConnectionError 的子類別，既有的 `except RedisError`
  照常走 fail-open / fail-closed 分支，只是從 0.5 s 變成 0 ms）。經過 REDIS_BREAKER_RESET_SECONDS 後 → HALF_OPEN。
- HALF_OPEN：只放行一個探測請求，其他請求仍直接失敗；探測成功 → CLOSED，失敗 → 再 OPEN 一輪。

Redis 回了錯誤（NOSCRIPT、NOPERM、WRONGTYPE 等 ResponseError）代表 Redis 活著，算成功；
呼叫端取消（CancelledError，例如 readiness 的 wait_for 逾時）不計入成敗。
"""
import logging
import time
from typing import Awaitable, Callable, TypeVar

import redis.asyncio as redis
from redis.asyncio.client import Pipeline
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.observability.metrics import REDIS_CIRCUIT_OPENED, REDIS_CIRCUIT_REJECTED, REDIS_CIRCUIT_STATE

logger = logging.getLogger(__name__)
T = TypeVar("T")

CLOSED, HALF_OPEN, OPEN = "closed", "half_open", "open"
# gauge 值越大越糟，multiprocess_mode="livemax" 會顯示所有 worker 中最糟的狀態
_STATE_VALUE = {CLOSED: 0, HALF_OPEN: 1, OPEN: 2}


class CircuitOpenError(RedisConnectionError):
    """breaker 開啟中，沒有連線 Redis 就直接失敗。"""


class CircuitBreaker:
    def __init__(self, name: str, failure_threshold: int, reset_timeout: float,
                 clock: Callable[[], float] = time.monotonic, on_failure: Callable[[], None] = lambda: None):
        self.name = name
        self.failure_threshold = failure_threshold
        self.reset_timeout = reset_timeout
        self._clock = clock
        self.on_failure = on_failure    # 每次連線失敗 / 逾時時呼叫
        self.state = CLOSED
        self.failures = 0
        self.opened_at = 0.0
        self._probing = False
        REDIS_CIRCUIT_STATE.labels(name).set(0)

    def _set_state(self, state: str) -> None:
        self.state = state
        REDIS_CIRCUIT_STATE.labels(self.name).set(_STATE_VALUE[state])

    def _before_call(self) -> bool:
        """回傳這次呼叫是否為探測；breaker 開啟時丟 CircuitOpenError。"""
        if self.state == CLOSED:
            return False
        if self.state == OPEN and self._clock() - self.opened_at >= self.reset_timeout:
            self._set_state(HALF_OPEN)
        if self.state == HALF_OPEN and not self._probing:
            self._probing = True
            return True
        REDIS_CIRCUIT_REJECTED.labels(self.name).inc()
        raise CircuitOpenError(f"Redis circuit '{self.name}' is open")

    def _open(self, reason: str) -> None:
        self.opened_at = self._clock()
        self._set_state(OPEN)
        REDIS_CIRCUIT_OPENED.labels(self.name).inc()
        logger.error("Redis circuit opened: skipping Redis for %.1fs", self.reset_timeout,
                     extra={"fields": {"redis": self.name, "reason": reason, "failures": self.failures}})

    def _on_success(self, probe: bool) -> None:
        if probe:
            self._probing = False
            logger.warning("Redis circuit closed: Redis is reachable again", extra={"fields": {"redis": self.name}})
            self._set_state(CLOSED)
        if self.state == CLOSED:
            self.failures = 0
        # OPEN 期間才完成的舊呼叫成功不關閉 breaker：交給探測決定，避免 Redis 時好時壞時反覆開關

    def _on_failure(self, probe: bool, exc: BaseException) -> None:
        self.on_failure()
        if probe:
            self._probing = False
            self._open(f"probe failed: {type(exc).__name__}")
            return
        if self.state != CLOSED:
            return
        self.failures += 1
        if self.failures >= self.failure_threshold:
            self._open(f"{self.failures} consecutive failures, last: {type(exc).__name__}: {exc}")

    async def call(self, fn: Callable[..., Awaitable[T]], *args, **kwargs) -> T:
        probe = self._before_call()
        try:
            result = await fn(*args, **kwargs)
        except (RedisConnectionError, RedisTimeoutError) as exc:
            self._on_failure(probe, exc)
            raise
        except ResponseError:
            self._on_success(probe)   # Redis 有回應，只是指令錯誤
            raise
        except BaseException:
            if probe:
                self._probing = False   # 呼叫端取消等：結果未知，下一個請求重新探測
            raise
        self._on_success(probe)
        return result


class BreakerPipeline(Pipeline):
    """pipeline 的指令在 execute() 才一次送出，breaker 包在 execute 上。"""

    def __init__(self, breaker: CircuitBreaker, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.breaker = breaker

    async def execute(self, raise_on_error: bool = True):
        return await self.breaker.call(super().execute, raise_on_error)


class BreakerRedis(redis.Redis):
    """每條指令（含 Lua script 的 EVALSHA / SCRIPT LOAD、pipeline）都經過 breaker 的 redis.asyncio.Redis。"""

    def __init__(self, *args, breaker: CircuitBreaker, **kwargs):
        super().__init__(*args, **kwargs)
        self.breaker = breaker

    async def execute_command(self, *args, **options):
        return await self.breaker.call(super().execute_command, *args, **options)

    def pipeline(self, transaction: bool = True, shard_hint=None) -> BreakerPipeline:
        return BreakerPipeline(self.breaker, self.connection_pool, self.response_callbacks, transaction, shard_hint)


class SuppressCircuitOpenLogs(logging.Filter):
    """
    breaker 開啟時每個請求都會在各自的 except RedisError 分支記一筆 warning（每秒上千筆），
    breaker 本身已在開啟 / 關閉時各記一筆，且 redis_errors_total 與 redis_circuit_rejected_total 仍照常計數。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info and isinstance(record.exc_info[1], CircuitOpenError):
            return False
        args = record.args if isinstance(record.args, tuple) else ()
        return not any(isinstance(a, CircuitOpenError) for a in args)
