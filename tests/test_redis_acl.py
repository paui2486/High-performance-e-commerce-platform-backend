"""
Redis ACL 白名單（docker/redis/start-redis.sh）必須涵蓋 app 實際送出的每一條指令與 key。

ACL 漏開權限時，限流與快取是 fail-open，請求照樣成功，只會在 log 留下 NOPERM，
功能卻悄悄失效（實際遇過：redis-py 的 incr() 送出 INCRBY，白名單只開了 INCR，登入失敗鎖定就失效了）。
這裡攔截 redis-py 送出的指令，逐一對照白名單，讓這類問題在測試階段就被抓到。
"""
import pathlib
import re
import time
from fnmatch import fnmatch
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import redis.asyncio as aioredis
from redis.asyncio.client import Pipeline
from redis.exceptions import NoScriptError

from app import ratelimit
from app.database import redis_client
from app.dependencies import auth
from app.services import product_cache

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "docker" / "redis" / "start-redis.sh"


def _acl(role: str):
    text = SCRIPT.read_text()
    block = re.search(rf"^\s*{role}\)\n(.*?);;", text, re.S | re.M).group(1)
    cmds = re.search(r"APP_CMDS='([^']*)'", block).group(1).split()
    keys = re.search(r"APP_KEYS='([^']*)'", block).group(1).split()
    conn = re.search(r"^CONNECTION='([^']*)'", text, re.M).group(1).split()
    return ({c[1:].lower() for c in cmds + conn if c.startswith("+")},
            [k[1:] for k in keys if k.startswith("~")])


STATE_CMDS, STATE_KEYS = _acl("state")
CACHE_CMDS, CACHE_KEYS = _acl("cache")
cache_client = aioredis.Redis()   # 測試環境沒有獨立的快取 Redis，用另一個 client 區分兩台


def _name(args) -> str:
    return "|".join(str(a).lower() for a in args[0].split()) if " " in args[0] else args[0].lower()


def _keys(args) -> list:
    name = _name(args)
    if name == "evalsha":
        n = int(args[2])
        return list(args[3:3 + n])
    if name in ("ping", "script|load", "time", "wait"):
        return []
    if name == "xreadgroup":
        streams = [(a.decode() if isinstance(a, bytes) else str(a)).upper() for a in args].index("STREAMS")
        rest = args[streams + 1:]
        return list(rest[:len(rest) // 2])
    if name == "del":
        return list(args[1:])
    return [args[1]]


class Recorder:
    def __init__(self):
        self.calls = []          # (instance, command, keys)
        self.noscript_once = True

    def record(self, instance, args):
        self.calls.append((instance, _name(args), _keys(args)))

    async def execute_command(self, client, *args, **kwargs):
        self.record(self._which(client.connection_pool), args)
        name = _name(args)
        if name == "evalsha" and self.noscript_once:
            self.noscript_once = False     # 第一次 EVALSHA 回 NOSCRIPT → redis-py 會 SCRIPT LOAD 後重送
            raise NoScriptError("NOSCRIPT")
        return {"exists": 0, "get": None, "evalsha": [1, 0], "script|load": "sha", "ttl": -2,
                "xreadgroup": [], "xautoclaim": ["0-0", [], []], "xlen": 0,
                "sscan": [0, ["1", "2"]]}.get(name, 1)

    async def pipeline_execute(self, pipe, raise_on_error=True):
        for args, _ in pipe.command_stack:
            self.record(self._which(pipe.connection_pool), args)
        return [None, -2] if pipe.command_stack and pipe.command_stack[0][0][0] == "GET" else [1, True]

    @staticmethod
    def _which(pool):
        return "cache" if pool is cache_client.connection_pool else "state"


@pytest.fixture
def rec():
    r = Recorder()

    async def exec_cmd(self, *args, **kwargs):
        return await r.execute_command(self, *args, **kwargs)

    async def pipe_exec(self, raise_on_error=True):
        return await r.pipeline_execute(self, raise_on_error)

    with patch.object(aioredis.Redis, "execute_command", exec_cmd), \
         patch.object(Pipeline, "execute", pipe_exec), \
         patch.object(auth, "redis_cache_client", cache_client), \
         patch.object(product_cache, "redis_cache_client", cache_client), \
         patch.object(ratelimit, "get_settings", return_value=SimpleNamespace(RATE_LIMIT_ENABLED=True)):
        yield r


async def _exercise_every_redis_path():
    # 高可用部署的設定：黑名單寫入多送 WAIT
    settings = auth.get_settings().model_copy(update={"REDIS_WAIT_REPLICAS": 1})
    with patch.object(auth, "get_settings", return_value=settings):
        await _exercise_auth_and_others()


async def _exercise_auth_and_others():
    payload = {"jti": "abc", "exp": time.time() + 600, "sub": "1"}
    await auth.is_token_revoked(payload, "tok")                 # 黑名單查詢
    await auth.revoke_token(payload, "tok")                     # 登出
    await auth.revoke_tokens([(payload, "tok"), ({**payload, "jti": "def"}, "tok2")])  # 登出（access + refresh，pipeline）
    await auth.consume_token(payload, "tok")                    # refresh 輪替（SET NX）
    user = SimpleNamespace(id=1, email="a@example.com", username="a", full_name=None, phone=None,
                           address=None, role="buyer", is_active=True, is_verified=False, token_version=0)
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    with patch.object(auth, "ReadSessionLocal", return_value=session), \
         patch.object(auth.user_repo, "get", AsyncMock(return_value=user)):
        await auth.load_user(1)                                 # 快取未命中：GET → 查 DB → SET
    await auth.invalidate_user_cache(1)
    await auth._check_token(payload, "tok", 1)
    await auth.mark_user_changed(1)                             # 管理員停用 / 改角色
    # 商品快取：詳情未命中回填（正常與 404 負快取）、列表未命中回填、寫入後失效
    await product_cache.get_product_json(7, AsyncMock(return_value=b'{"id":7}'))
    await product_cache.get_product_json(8, AsyncMock(return_value=None))
    key = product_cache.list_cache_key(cursor=None, skip=0, limit=20, category="cat1")
    await product_cache.get_list_json(key, AsyncMock(return_value=(b"[]", None)))
    await product_cache.invalidate_products([7, 8])
    await ratelimit.hit(ratelimit.LOGIN_PER_IP, "1.2.3.4")      # GCRA（含 NOSCRIPT → SCRIPT LOAD）
    await ratelimit.check_login_allowed("someone")              # 登入失敗計數
    await ratelimit.record_login_failure("someone")
    await ratelimit.clear_login_failures("someone")
    await redis_client.ping()                                   # /health/ready
    await cache_client.ping()
    await _exercise_flash_sale()


async def _exercise_flash_sale():
    from datetime import datetime, timedelta, timezone
    from app.jobs import flash_sale_worker
    from app.schemas.flash_sale import FlashPurchase
    from app.services import flash_sale as fs
    now = datetime.now(timezone.utc)
    fs._sold_out_until.clear()       # 上一個測試的「已售完」本地快取會讓搶購不送 Redis
    await fs.init_sale_keys(redis_client, 5, 100, now, now + timedelta(hours=1))        # 建立活動
    await fs.flash_sale_service.purchase(5, 1, FlashPurchase(shipping_address="Taipei"))  # 搶購 Lua
    with pytest.raises(Exception):
        await fs.flash_sale_service.get_reservation("0" * 32, 1)                      # 查詢結果（不存在 → 404）
    await fs.get_inflight(redis_client, 5)                                             # 結算前檢查
    await fs.expire_sale_keys(redis_client, 5)                                         # 結算後
    # worker：建立 group、讀取（自己的 pending / XAUTOCLAIM / 新的）、回報結果並 ack
    settings = SimpleNamespace(FLASH_WORKER_BATCH_SIZE=10, FLASH_WORKER_CLAIM_IDLE_MS=1000, FLASH_WORKER_BLOCK_MS=1)
    await flash_sale_worker.ensure_group(redis_client)
    await flash_sale_worker._read(redis_client, "c1", {"own_pending": True, "last_claim": 0.0}, settings)
    await redis_client.xlen(fs.STREAM)
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    session.commit = AsyncMock()
    entries = [("1-0", {"rid": "a" * 32, "user": "1", "sale": "5", "addr": "x"}),
               ("2-0", {"rid": "b" * 32, "user": "2", "sale": "5", "addr": "x"})]
    with patch.object(fs, "_process_sale", AsyncMock(return_value={
            "a" * 32: ("confirmed", 10, 20), "b" * 32: ("failed", "sale_closed")})):
        await fs.process_entries(lambda: session, redis_client, entries)
    # 登記關注（已進入預熱時段：同時寫自己的使用者快取）與開賣前預熱（SSCAN 登記名單 → 寫使用者快取 → 標記）
    sale = SimpleNamespace(id=5, starts_at=now + timedelta(seconds=30), ends_at=now + timedelta(hours=1))
    buyer = auth.User(id=1, email="a@example.com", username="a", role="buyer", is_active=True, is_verified=False, token_version=0)
    with patch.object(fs.FlashSaleService, "_get_sale", AsyncMock(return_value=sale)):
        await fs.flash_sale_service.subscribe(MagicMock(), 5, buyer)
    db = MagicMock()
    db.__aenter__ = AsyncMock(return_value=db)
    db.__aexit__ = AsyncMock(return_value=False)
    db.execute = AsyncMock(side_effect=[
        MagicMock(scalars=lambda: MagicMock(all=lambda: [sale])),
        MagicMock(scalars=lambda: MagicMock(all=lambda: [buyer])),
    ])
    assert await fs.prewarm_flash_sales(lambda: db, redis_client, now) == 1


@pytest.mark.asyncio
async def test_every_command_the_app_sends_is_allowed(rec):
    await _exercise_every_redis_path()
    sent = {(inst, cmd) for inst, cmd, _ in rec.calls}
    # 確認真的走過每條路徑（避免 patch 失效時測試空轉通過）
    assert {"exists", "set", "evalsha", "script|load", "get", "ttl", "incrby", "expire", "del", "ping",
            "hset", "xgroup|create", "xreadgroup", "xautoclaim", "xlen", "srem", "decrby", "xack", "xdel",
            "sadd", "sscan", "wait"} <= \
        {cmd for inst, cmd in sent if inst == "state"}
    assert {"get", "set", "del", "ping"} <= {cmd for inst, cmd in sent if inst == "cache"}
    denied = sorted((inst, cmd) for inst, cmd in sent
                    if cmd not in (STATE_CMDS if inst == "state" else CACHE_CMDS))
    assert not denied, f"ACL 白名單缺少這些指令（docker/redis/start-redis.sh）：{denied}"


@pytest.mark.asyncio
async def test_every_key_the_app_touches_matches_its_prefixes(rec):
    await _exercise_every_redis_path()
    bad = [(inst, cmd, k) for inst, cmd, keys in rec.calls for k in keys
           if not any(fnmatch(k, p) for p in (STATE_KEYS if inst == "state" else CACHE_KEYS))]
    assert not bad, f"key 不在該 Redis 的 ACL key 前綴內：{bad}"


def test_lua_script_commands_are_allowed():
    """Lua script 內的 redis.call 也受 ACL 限制。"""
    from app.services import flash_sale
    used = {m.lower() for m in re.findall(r"redis\.call\('(\w+)'", ratelimit._GCRA_LUA)}
    assert used == {"time", "get", "set"}
    assert used <= STATE_CMDS
    used = {m.lower() for m in re.findall(r"redis\.call\('(\w+)'", flash_sale.PURCHASE_LUA)}
    assert used == {"hmget", "time", "sismember", "get", "decr", "sadd", "incr", "xadd", "set"}
    assert used <= STATE_CMDS


def test_dangerous_commands_are_not_granted_to_app():
    for cmds in (STATE_CMDS, CACHE_CMDS):
        for c in ("flushall", "flushdb", "config|set", "config|get", "keys", "scan", "debug", "eval",
                  "script|flush", "shutdown", "monitor", "client|kill", "acl|setuser", "module|load", "info"):
            assert c not in cmds
        assert not any(c.startswith("@") for c in cmds), "app 不應以 category 授權"
