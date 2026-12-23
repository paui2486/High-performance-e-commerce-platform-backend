"""狀態 Redis 高可用：以假的 Sentinel / Redis（真正的 TCP + RESP）驗證找主節點、failover 後重連、WAIT。"""
import asyncio
import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import redis.asyncio as redis
from fastapi import HTTPException
from redis.asyncio.retry import Retry
from redis.asyncio.sentinel import MasterNotFoundError, SentinelConnectionPool
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError

from app.dependencies import auth
from app.jobs import flash_sale_worker
from app.redis_breaker import CLOSED, OPEN, BreakerRedis, CircuitBreaker
from app.redis_sentinel import mark_idle_stale, parse_sentinels, state_redis_kwargs
from app.utils.security import create_access_token, create_refresh_token, decode_token


class Node:
    """最小的 RESP server；每條連線收到的指令依序記在 connections。"""

    def __init__(self, handler):
        self.handler, self.connections, self.writers = handler, [], []

    async def start(self):
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def stop(self):
        self.server.close()
        for w in self.writers:
            w.close()
        await asyncio.sleep(0)

    async def _serve(self, reader, writer):
        log = []
        self.connections.append(log)
        self.writers.append(writer)
        try:
            while line := await reader.readline():
                args = []
                for _ in range(int(line[1:])):
                    size = int((await reader.readline())[1:])
                    args.append((await reader.readexactly(size + 2))[:-2].decode())
                log.append(args)
                writer.write(self.handler(args))
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    def commands(self):
        return [a for log in self.connections for a in log if a[0] not in ("CLIENT", "AUTH", "HELLO")]


def _bulk(items):
    return b"*%d\r\n" % len(items) + b"".join(b"$%d\r\n%s\r\n" % (len(i), i.encode()) for i in items)


def sentinel_node(state):
    """state["master"]：目前主節點的 port；None = 主節點下線、尚未選出新的。"""
    def handle(args):
        if args[0] == "SENTINEL":
            port, flags = state["master"] or 1, "master" if state["master"] else "master,s_down,o_down"
            flags += state.get("extra_flags", "")
            fields = ["name", "state", "ip", "127.0.0.1", "port", str(port), "flags", flags,
                      "num-other-sentinels", "2", "config-epoch", str(state.get("epoch", 1))]
            return b"*1\r\n" + _bulk(fields)
        return b"+OK\r\n"
    return Node(handle)


def redis_node(acks=1, readonly=None, noreplicas=None):
    def handle(args):
        if args[0] == "WAIT":
            return b":%d\r\n" % acks
        if args[0] == "SET" and noreplicas and noreplicas["on"]:
            return b"-NOREPLICAS Not enough good replicas to write.\r\n"
        if args[0] == "SET" and readonly and readonly["on"]:
            return b"-READONLY You can't write against a read only replica.\r\n"
        return b"+OK\r\n"
    return Node(handle)


def settings(sentinels=None, **kw):
    base = dict(REDIS_SENTINELS=sentinels, REDIS_SENTINEL_MASTER="state", REDIS_SENTINEL_USERNAME="app",
                REDIS_SENTINEL_PASSWORD="sp", REDIS_HOST="single", REDIS_PORT=6379, REDIS_DB=0,
                REDIS_USERNAME="app", REDIS_PASSWORD="rp", REDIS_SOCKET_TIMEOUT=0.5, REDIS_CONNECT_TIMEOUT=0.5,
                REDIS_WAIT_REPLICAS=1, REDIS_WAIT_TIMEOUT_MS=300, FLASH_WORKER_BLOCK_MS=1000)
    return SimpleNamespace(**{**base, **kw})


async def _raise(exc):
    raise exc


def client(cfg, threshold=100):
    kwargs = state_redis_kwargs(
        cfg, decode_responses=True, socket_timeout=0.5, socket_connect_timeout=0.5,
        retry=Retry(NoBackoff(), retries=1, supported_errors=(RedisConnectionError,)),
        retry_on_error=[RedisConnectionError])
    r = BreakerRedis(breaker=CircuitBreaker("test", threshold, 5.0), **kwargs)
    r.breaker.on_failure = lambda: mark_idle_stale(r.connection_pool)
    return r


# ---- 設定 --------------------------------------------------------------------

def test_parse_sentinels():
    assert parse_sentinels(None) == parse_sentinels("") == []
    assert parse_sentinels("a:1, b , c:26380,") == [("a", 1), ("b", 26379), ("c", 26380)]
    for bad in ("a:x", ":26379", "a:"):
        with pytest.raises(ValueError):
            parse_sentinels(bad)


def test_single_node_mode_when_sentinels_not_configured():
    kwargs = state_redis_kwargs(settings(), socket_timeout=1)
    assert kwargs == {"host": "single", "port": 6379, "db": 0, "username": "app", "password": "rp", "socket_timeout": 1}


def test_worker_uses_sentinel_and_keeps_its_long_socket_timeout():
    """worker 的 XREADGROUP BLOCK 需要較長的 timeout；詢問 Sentinel 則維持短 timeout。"""
    pool = flash_sale_worker.make_redis(settings("s1:26379,s2:26379")).connection_pool
    assert isinstance(pool, SentinelConnectionPool)
    assert pool.connection_kwargs["socket_timeout"] == 6 and pool.connection_kwargs["health_check_interval"] == 30
    assert pool.sentinel_manager.sentinels[0].connection_pool.connection_kwargs["socket_timeout"] == 0.5
    assert flash_sale_worker.make_redis(settings()).connection_pool.connection_kwargs["host"] == "single"


# ---- 找主節點與 failover -------------------------------------------------------

@pytest.mark.asyncio
async def test_follows_the_master_after_failover_and_skips_dead_sentinels():
    old, new = await redis_node().start(), await redis_node().start()
    state = {"master": old.port}
    dead, alive = await sentinel_node(state).start(), await sentinel_node(state).start()
    r = client(settings(f"127.0.0.1:{dead.port},127.0.0.1:{alive.port}"))
    try:
        assert await r.set("bl:1", "1") is True
        await dead.stop()                      # 一個 Sentinel 也掛了
        await old.stop()                       # 主節點掛掉，Sentinel 尚未選出新的
        state["master"] = None
        with pytest.raises(MasterNotFoundError):
            await r.set("bl:2", "1")
        state["master"] = new.port             # failover 完成
        assert await r.set("bl:3", "1") is True
    finally:
        await r.aclose(close_connection_pool=True)
        for n in (new, alive):
            await n.stop()
    assert [c[1] for c in old.commands()] == ["bl:1"]
    assert [c[1] for c in new.commands()] == ["bl:3"]


@pytest.mark.asyncio
async def test_reconnects_when_the_old_master_was_demoted_to_replica():
    readonly = {"on": False}
    old, new = await redis_node(readonly=readonly).start(), await redis_node().start()
    state = {"master": old.port}
    s = await sentinel_node(state).start()
    r = client(settings(f"127.0.0.1:{s.port}"))
    try:
        await r.set("bl:1", "1")
        readonly["on"], state["master"] = True, new.port   # 連線沒斷，但對方已變成副本
        assert await r.set("bl:2", "1") is True            # 同一個請求內就換到新主節點
    finally:
        await r.aclose(close_connection_pool=True)
        for n in (old, new, s):
            await n.stop()
    assert [c[1] for c in new.commands()] == ["bl:2"]


@pytest.mark.asyncio
async def test_noreplicas_moves_to_the_new_master_without_tripping_the_breaker():
    """舊主節點恢復後副本已改接別人：這次寫入失敗，但下次就連到新主節點，不會卡在舊節點上。"""
    noreplicas = {"on": False}
    old, new = await redis_node(noreplicas=noreplicas).start(), await redis_node().start()
    state = {"master": old.port}
    s = await sentinel_node(state).start()
    r = client(settings(f"127.0.0.1:{s.port}"), threshold=1)
    try:
        await r.set("bl:1", "1")
        noreplicas["on"], state["master"] = True, new.port
        with pytest.raises(ResponseError):
            pipe = r.pipeline(transaction=False)
            pipe.set("bl:2", "1").wait(1, 300)      # pipeline 中途出錯，後面的回應仍要讀完
            await pipe.execute()
        assert r.breaker.state == CLOSED
        assert await r.set("bl:3", "1") is True
    finally:
        await r.aclose(close_connection_pool=True)
        for n in (old, new, s):
            await n.stop()
    assert [c[1] for c in new.commands()] == ["bl:3"]


@pytest.mark.asyncio
async def test_idle_connections_are_not_reused_after_a_connection_failure():
    """舊主節點卡住又恢復：閒置連線沒有斷，直接沿用會寫進已被取代的主節點而遺失。"""
    old, new = await redis_node().start(), await redis_node().start()
    state = {"master": old.port}
    s = await sentinel_node(state).start()
    r = client(settings(f"127.0.0.1:{s.port}"))
    try:
        await asyncio.gather(*[r.set(f"bl:{i}", "1") for i in range(3)])
        assert len(r.connection_pool._available_connections) == 3
        state["master"] = new.port
        with pytest.raises(RedisConnectionError):       # 任何一條指令逾時 / 斷線
            await r.breaker.call(_raise, RedisConnectionError("timeout"))
        await r.ping()
        await asyncio.gather(*[r.set(f"bl:n{i}", "1") for i in range(3)])
    finally:
        await r.aclose(close_connection_pool=True)
        for n in (old, new, s):
            await n.stop()
    assert len(old.commands()) == 3 and len(new.commands()) == 4


@pytest.mark.asyncio
async def test_ignores_the_sentinel_leading_a_failover():
    """主導切換的 Sentinel 在收尾完成前仍回報舊主節點，要改問其他 Sentinel。"""
    old, new = await redis_node().start(), await redis_node().start()
    leader = await sentinel_node({"master": old.port, "extra_flags": ",failover_in_progress"}).start()
    other = await sentinel_node({"master": new.port}).start()
    r = client(settings(f"127.0.0.1:{leader.port},127.0.0.1:{other.port}"))
    try:
        assert await r.set("bl:1", "1") is True
    finally:
        await r.aclose(close_connection_pool=True)
        for n in (old, new, leader, other):
            await n.stop()
    assert old.commands() == [] and [c[1] for c in new.commands()] == ["bl:1"]


async def _discover(*states):
    nodes = [await sentinel_node(s).start() for s in states]
    r = client(settings(",".join(f"127.0.0.1:{n.port}" for n in nodes)))
    try:
        return await r.connection_pool.get_master_address()
    finally:
        await r.aclose(close_connection_pool=True)
        for s in r.connection_pool.sentinel_manager.sentinels:
            await s.aclose()
        for n in nodes:
            await n.stop()


@pytest.mark.asyncio
async def test_no_master_while_only_the_leader_knows_about_the_switch():
    """舊主節點（1000）卡住後恢復，其他 Sentinel 又認為它健康，但切換已在進行：寫進去必定遺失。"""
    leading = {"master": 1000, "extra_flags": ",failover_in_progress"}
    with pytest.raises(MasterNotFoundError):
        await _discover({"master": 1000}, leading, {"master": 1000})
    assert await _discover({"master": 1000}, leading, {"master": 2000, "epoch": 2}) == ("127.0.0.1", 2000)


@pytest.mark.asyncio
async def test_newest_config_epoch_wins_over_a_stale_sentinel():
    assert await _discover({"master": 1000, "epoch": 3}, {"master": 2000, "epoch": 4}) == ("127.0.0.1", 2000)


@pytest.mark.asyncio
async def test_unresponsive_sentinel_does_not_delay_discovery():
    """其中一台主機沒有回應時，不必每次建立連線都等到 0.5 秒逾時。"""
    async def silent(reader, writer):
        await reader.read()
        writer.close()
    hung = await asyncio.start_server(silent, "127.0.0.1", 0)
    nodes = [await sentinel_node({"master": 1000}).start() for _ in range(2)]
    ports = [hung.sockets[0].getsockname()[1]] + [n.port for n in nodes]
    r = client(settings(",".join(f"127.0.0.1:{p}" for p in ports)))
    started = asyncio.get_running_loop().time()
    assert await r.connection_pool.get_master_address() == ("127.0.0.1", 1000)
    assert asyncio.get_running_loop().time() - started < 0.3
    for s in r.connection_pool.sentinel_manager.sentinels:
        await s.aclose()
    hung.close()
    for n in nodes:
        await n.stop()


@pytest.mark.asyncio
async def test_missing_master_opens_the_breaker():
    s = await sentinel_node({"master": None}).start()
    r = client(settings(f"127.0.0.1:{s.port}"), threshold=2)
    try:
        for _ in range(2):
            with pytest.raises(MasterNotFoundError):
                await r.ping()
        assert r.breaker.state == OPEN
    finally:
        await r.aclose(close_connection_pool=True)
        await s.stop()


# ---- WAIT：黑名單寫入等副本確認 --------------------------------------------------

async def _with_node(acks, fn, **cfg):
    node = await redis_node(acks=acks).start()
    r = redis.Redis(host="127.0.0.1", port=node.port, decode_responses=True)
    try:
        with patch.object(auth, "redis_client", r), patch.object(auth, "get_settings", lambda: settings(**cfg)):
            return await fn(), node
    finally:
        await r.aclose()
        await node.stop()


@pytest.mark.asyncio
async def test_logout_waits_for_a_replica_on_the_same_connection_without_multi():
    a, b = create_access_token(1), create_refresh_token(1)
    _, node = await _with_node(1, lambda: auth.revoke_tokens([(decode_token(a), a), (decode_token(b), b)]))
    log, = node.connections     # WAIT 只對同一條連線先前的寫入有效
    assert [c[0] for c in log if c[0] != "CLIENT"] == ["SET", "SET", "WAIT"]   # 在 MULTI 裡 WAIT 不會等
    assert log[-1] == ["WAIT", "1", "300"]


@pytest.mark.asyncio
async def test_logout_is_503_when_no_replica_acknowledges():
    t = create_access_token(1)

    async def logout():
        with pytest.raises(HTTPException) as exc:
            await auth.revoke_token(decode_token(t), t)
        return exc.value.status_code
    status, _ = await _with_node(0, logout)
    assert status == 503


@pytest.mark.asyncio
async def test_refresh_still_succeeds_when_no_replica_acknowledges():
    """舊 token 已在主節點註銷；此時回 503，重試必定 401，使用者會被迫重新登入。"""
    t = create_refresh_token(1)
    ok, node = await _with_node(0, lambda: auth.consume_token(decode_token(t), t))
    assert ok is True and node.commands()[-1][0] == "WAIT"


@pytest.mark.asyncio
async def test_no_wait_in_single_node_mode():
    t = create_access_token(1)
    _, node = await _with_node(0, lambda: auth.revoke_token(decode_token(t), t), REDIS_WAIT_REPLICAS=0)
    assert [c[0] for c in node.commands()] == ["SET"]


# ---- 部署設定一致性 ------------------------------------------------------------

def test_sentinel_master_name_and_acl_match_the_app():
    from app.config import Settings
    script = open("docker/redis/start-sentinel.sh", encoding="utf-8").read()
    assert re.search(r"^NAME=(\w+)", script, re.M).group(1) == Settings.model_fields["REDIS_SENTINEL_MASTER"].default
    app_acl = re.search(r"^user app .*$", script, re.M).group(0)
    assert "-@all" in app_acl and app_acl.endswith("$CONNECTION +sentinel|masters")   # 只能查主節點，不能改


def test_wait_timeout_is_shorter_than_socket_timeout():
    """WAIT 比 socket timeout 久的話，副本變慢會被當成 Redis 逾時，觸發 circuit breaker。"""
    from app.config import Settings
    f = Settings.model_fields
    assert f["REDIS_WAIT_TIMEOUT_MS"].default / 1000 < f["REDIS_SOCKET_TIMEOUT"].default
