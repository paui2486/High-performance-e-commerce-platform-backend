"""
狀態 Redis 高可用：經 Redis Sentinel 找到目前的主節點。

設定 REDIS_SENTINELS 時啟用；未設定時維持單機連線（REDIS_HOST，本機開發用）。

- 每次「建立新連線」時向 Sentinel 詢問主節點位址；既有連線照常重複使用，正常情況沒有額外成本。
- 主節點掛掉 → 連線中斷 → 重連時重新詢問。Sentinel 還沒選出新主節點時丟 MasterNotFoundError
  （ConnectionError 的子類別），所以 circuit breaker 與既有的 fail-open / fail-closed 分支照常運作。
- 舊主節點被降為副本時，redis-py 把 READONLY 錯誤轉成 ConnectionError 並丟掉連線，下次就會連到新主節點。
- 舊主節點「卡住又恢復」時，它仍以為自己是主節點，約 10 秒後才會被 Sentinel 降級；這段時間寫進去的資料都會遺失。
  所以任何一次連線失敗 / 逾時（mark_idle_stale）或收到 NOREPLICAS（副本都已改接別人）時，把連線標記為過期，
  下次使用前先斷線、重新詢問 Sentinel（實測修正前遺失 29 筆已回成功的寫入，且寫入錯誤持續 16 秒）。
"""
import asyncio
from typing import List, Optional, Tuple

from redis.asyncio.sentinel import (
    MasterNotFoundError,
    Sentinel,
    SentinelConnectionPool,
    SentinelManagedConnection,
)
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError


def parse_sentinels(value: Optional[str]) -> List[Tuple[str, int]]:
    """「host:port,host:port」→ [(host, port)]；省略 port 時為 26379。"""
    nodes = []
    for item in (value or "").split(","):
        item = item.strip()
        if not item:
            continue
        host, sep, port = item.rpartition(":")
        if not sep:
            host, port = item, "26379"
        if not host or not port.isdigit():
            raise ValueError(f"REDIS_SENTINELS 格式錯誤：{item!r}，應為 host:port,host:port")
        nodes.append((host, int(port)))
    return nodes


class _Connection(SentinelManagedConnection):
    stale = False    # True：不確定對方是否仍是主節點，下次使用前重新連線

    async def connect(self):
        # 連線池每次借出連線都會呼叫 connect()（已連線時立即返回）
        if self.stale:
            await self.disconnect(nowait=True)
            self.stale = False
        await super().connect()

    async def read_response(self, *args, **kwargs):
        try:
            return await super().read_response(*args, **kwargs)
        except ResponseError as exc:
            # 不轉成 ConnectionError：主節點真的沒有副本時讀取仍正常，不應觸發 circuit breaker 而連讀取一起停掉
            if "NOREPLICAS" in str(exc):
                self.stale = True
            raise


def mark_idle_stale(pool) -> None:
    """連線池中閒置的連線下次使用前都重新詢問 Sentinel。單機模式的連線池沒有影響。"""
    if isinstance(pool, SentinelConnectionPool):
        for connection in pool._available_connections:
            connection.stale = True


class _Sentinel(Sentinel):
    """
    同時詢問所有 Sentinel，而不是採用第一個回答。

    切換期間各 Sentinel 的答案不一致：新主節點已選出，但約 1 秒內只有主導切換的那個知道，其他的仍回報舊主節點；
    之後反過來，主導者要等所有副本改接完（最多數秒）才更新。只問一個的話，不是把寫入送進即將被丟棄的舊主節點
    （卡住又恢復時實測遺失約 0.3 秒的寫入），就是切換完成後還一直連到舊主節點。
    """
    GRACE_SECONDS = 0.05    # 過半數回答後，最多再等其他 Sentinel 這麼久（某台主機整台掛掉時不必每次都等到逾時）

    async def _states(self, service_name: str) -> List[dict]:
        pending = {asyncio.ensure_future(s.sentinel_masters()) for s in self.sentinels}
        states, answered, timeout = [], 0, None
        try:
            while pending:
                done, pending = await asyncio.wait(pending, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    break
                for task in done:
                    try:
                        state = task.result().get(service_name)
                    except (RedisConnectionError, RedisTimeoutError):
                        continue
                    answered += 1
                    if state:
                        states.append(state)
                if answered > len(self.sentinels) // 2:
                    timeout = self.GRACE_SECONDS
        finally:
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        return states

    async def discover_master(self, service_name: str) -> Tuple[str, int]:
        states = await self._states(service_name)
        switching_from = {(s["ip"], s["port"]) for s in states if "failover_in_progress" in s["flags"]}
        healthy = [s for s in states if self.check_master_state(s, service_name)
                   and (s["ip"], s["port"]) not in switching_from]
        if not healthy:
            raise MasterNotFoundError(f"No master found for {service_name!r} ({len(states)} Sentinel(s) answered)")
        # config-epoch 每次切換遞增：答案不同時（例如某個 Sentinel 剛從網路分割恢復）採用最新的
        newest = max(healthy, key=lambda s: int(s["config-epoch"]))
        return newest["ip"], newest["port"]


def state_redis_kwargs(settings, **connection) -> dict:
    """
    建立狀態 Redis client（redis.asyncio.Redis 或子類別）用的參數；connection 為 timeout / retry 等連線參數。
    單機模式回傳 host / port；Sentinel 模式回傳 connection_pool。
    """
    connection.update(
        db=settings.REDIS_DB,
        username=settings.REDIS_USERNAME or None,
        password=settings.REDIS_PASSWORD or None,
    )
    nodes = parse_sentinels(settings.REDIS_SENTINELS)
    if not nodes:
        return {"host": settings.REDIS_HOST, "port": settings.REDIS_PORT, **connection}
    sentinel = _Sentinel(nodes, sentinel_kwargs={
        "username": settings.REDIS_SENTINEL_USERNAME or None,
        "password": settings.REDIS_SENTINEL_PASSWORD or None,
        "decode_responses": True,
        "socket_timeout": settings.REDIS_SOCKET_TIMEOUT,
        "socket_connect_timeout": settings.REDIS_CONNECT_TIMEOUT,
    })
    return {"connection_pool": SentinelConnectionPool(
        settings.REDIS_SENTINEL_MASTER, sentinel, connection_class=_Connection, **connection)}
