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
    if name in ("ping", "script|load", "time"):
        return []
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
        return {"exists": 0, "get": None, "evalsha": [1, 0], "script|load": "sha", "ttl": -2}.get(name, 1)

    async def pipeline_execute(self, pipe, raise_on_error=True):
        for args, _ in pipe.command_stack:
            self.record(self._which(pipe.connection_pool), args)
        return [None, -2] if pipe.command_stack[0][0][0] == "GET" else [1, True]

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
    payload = {"jti": "abc", "exp": time.time() + 600, "sub": "1"}
    await auth.is_token_revoked(payload, "tok")                 # 黑名單查詢
    await auth.revoke_token(payload, "tok")                     # 登出
    await auth.revoke_tokens([(payload, "tok"), ({**payload, "jti": "def"}, "tok2")])  # 登出（access + refresh，pipeline）
    await auth.consume_token(payload, "tok")                    # refresh 輪替（SET NX）
    user = SimpleNamespace(id=1, email="a@example.com", username="a", full_name=None, phone=None,
                           address=None, role="buyer", is_active=True, is_verified=False)
    session = MagicMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    with patch.object(auth, "ReadSessionLocal", return_value=session), \
         patch.object(auth.user_repo, "get", AsyncMock(return_value=user)):
        await auth.load_user(1)                                 # 快取未命中：GET → 查 DB → SET
    await auth.invalidate_user_cache(1)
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


@pytest.mark.asyncio
async def test_every_command_the_app_sends_is_allowed(rec):
    await _exercise_every_redis_path()
    sent = {(inst, cmd) for inst, cmd, _ in rec.calls}
    # 確認真的走過每條路徑（避免 patch 失效時測試空轉通過）
    assert {"exists", "set", "evalsha", "script|load", "get", "ttl", "incrby", "expire", "del", "ping"} <= \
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
    used = {m.lower() for m in re.findall(r"redis\.call\('(\w+)'", ratelimit._GCRA_LUA)}
    assert used == {"time", "get", "set"}
    assert used <= STATE_CMDS


def test_dangerous_commands_are_not_granted_to_app():
    for cmds in (STATE_CMDS, CACHE_CMDS):
        for c in ("flushall", "flushdb", "config|set", "config|get", "keys", "scan", "debug", "eval",
                  "script|flush", "shutdown", "monitor", "client|kill", "acl|setuser", "module|load", "info"):
            assert c not in cmds
        assert not any(c.startswith("@") for c in cmds), "app 不應以 category 授權"
