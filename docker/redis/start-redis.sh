#!/bin/sh
# Redis 啟動腳本：從 Docker secrets 產生 ACL 檔後啟動 redis-server。
#   start-redis.sh <state|cache> [redis-server 參數...]
#
# 使用者（每次啟動依 secrets 重新產生；不使用 ACL SAVE，執行期間的 ACL 變更重啟後消失）：
#   default   管理員（維運以 redis-cli 手動操作）。全部權限，以 redis_admin_password 保護；
#             沒有密碼的連線一律 NOAUTH。原本 requirepass 時 app 用的就是它，現在 app 不再使用。
#   app       API / order_expirer。只開放程式實際用到的指令，只能存取自己的 key 前綴
#   exporter  redis_exporter。只能讀取狀態資訊（INFO、CONFIG GET …），不能讀寫任何 key
#   replica   （只有 state）副本向主節點複寫用：PSYNC / REPLCONF / PING
#   sentinel  （只有 state）Sentinel 監控與 failover 用：INFO、切換主從、CONFIG REWRITE，不能讀寫任何 key
#
# 主從角色（只有 state）：
#   第一次啟動依環境變數 REDIS_REPLICAOF（「主機 port」；未設定 = 主節點）決定，之後以 /data/redis-state.conf 為準。
#   Sentinel 切換主從後會對各節點執行 CONFIG REWRITE，把新角色寫進這個檔案，容器重啟才不會退回最初的主從關係。
#   每次啟動只保留檔案中的 replicaof，其餘設定依 compose 參數與 secrets 重新產生（換密碼、改參數才會生效）。
#   REDIS_ANNOUNCE_HOST / REDIS_ANNOUNCE_PORT：其他節點、Sentinel、app 連到這個節點的位址。
#   檔案含複寫密碼的明文（masterauth 無法用雜湊），權限 0600。
#
# 為什麼不停用 default、另開 admin：Redis 7.4 重播 AOF 時，MULTI/EXEC 區塊（多個寫入的 Lua script
# 會以 MULTI/EXEC 寫進 AOF）是以 default 的權限檢查。default 停用時這些寫入在重啟後被拒絕、資料無聲遺失
# （實測：寫兩個 key 的 Lua script，重啟後兩個 key 都消失，errorstats 出現 NOPERM）。
#
# ACL 檔只存密碼的 SHA-256（#<hash>），不存明文；檔案權限 0600，只在容器內 /tmp。
set -eu

role=${1:?usage: start-redis.sh <state|cache> [redis-server args...]}
shift

secret_value() {
    f="/run/secrets/$1"
    if [ ! -s "$f" ]; then
        echo "start-redis.sh: secret $1 不存在或為空（$f），請先執行 docker/generate_secrets.sh" >&2
        exit 1
    fi
    # 與 app（app/config.py）讀取方式一致：只去掉檔尾的換行（\n、\r\n），密碼內容原樣保留
    v=$(cat "$f")
    printf '%s' "$v" | sed '$ s/\r*$//'
}

secret_hash() {
    v=$(secret_value "$1")
    printf '%s' "$v" | sha256sum | cut -d' ' -f1
}

# 每個 app 連線建立時，redis-py 會送 HELLO / CLIENT SETINFO；健康檢查用 PING
CONNECTION='+ping +hello +client|setinfo +client|setname'

case "$role" in
    state)
        # bl:*  token 黑名單（app/dependencies/auth.py）：EXISTS / SET；bl:user:*  帳號剛變更的使用者（停用、改角色、改密碼、登出所有裝置）
        # rl:*  限流（app/ratelimit.py）：GCRA Lua script（EVALSHA，首次 SCRIPT LOAD；script 內 GET / SET / TIME）、
        #       登入失敗計數（GET / TTL / INCRBY / EXPIRE / DEL；redis-py 的 incr() 實際送出 INCRBY）
        # fs:*  秒殺（app/services/flash_sale.py）：搶購 Lua script（HMGET / TIME / SISMEMBER / GET / DECR / SADD /
        #       INCR / XADD / SET）；建立活動 SET / HSET；worker（app/jobs/flash_sale_worker.py）XGROUP CREATE /
        #       XREADGROUP / XAUTOCLAIM / XLEN / XACK / XDEL / SREM / INCRBY / DECRBY；結算 GET / EXPIRE；
        #       登記關注 SADD / EXPIRE、開賣前預熱 EXISTS / SSCAN / SET（買家資料寫入快取 Redis 的 user:*）
        # WAIT：登出 / refresh 的黑名單寫入等副本確認（app/dependencies/auth.py）
        # 新增 Redis 操作時，tests/test_redis_acl.py 會檢查送出的指令是否都在這份白名單內
        APP_KEYS='~bl:* ~rl:* ~fs:*'
        APP_CMDS='+get +set +exists +del +incrby +expire +ttl +time +evalsha +script|load +hset +hmget +sismember +sadd +srem +incr +decr +decrby +xadd +xgroup|create +xreadgroup +xautoclaim +xlen +xack +xdel +sscan +wait'
        ;;
    cache)
        # user:*     使用者快取（app/dependencies/auth.py；秒殺開賣前預熱也寫這裡）：GET / SET / DEL
        # product:*  商品詳情快取、plist:* 商品列表快取（app/services/product_cache.py）：GET / SET / DEL
        # 新增快取種類時，要在這裡加上 key 前綴
        APP_KEYS='~user:* ~product:* ~plist:*'
        APP_CMDS='+get +set +del'
        ;;
    *)
        echo "start-redis.sh: unknown role '$role' (expected state|cache)" >&2
        exit 1
        ;;
esac

umask 077
cat > /tmp/users.acl <<ACL
user default on #$(secret_hash redis_admin_password) ~* &* +@all
user app on #$(secret_hash redis_app_password) resetkeys $APP_KEYS resetchannels -@all $APP_CMDS $CONNECTION
user exporter on #$(secret_hash redis_exporter_password) resetkeys resetchannels -@all $CONNECTION +info +config|get +client|list +slowlog|get +slowlog|len +latency|latest +latency|histogram +memory|stats +select
ACL

if [ "$role" = state ]; then
    cat >> /tmp/users.acl <<ACL
user replica on #$(secret_hash redis_replication_password) resetkeys resetchannels -@all +psync +replconf +ping
user sentinel on #$(secret_hash redis_sentinel_password) resetkeys resetchannels &__sentinel__:hello -@all +ping +info +role +multi +exec +slaveof +replicaof +config|rewrite +publish +subscribe +client|setname +client|kill +script|kill
ACL
    conf=/data/redis-state.conf
    if [ -f "$conf" ]; then
        replicaof=$(sed -n 's/^\(replicaof\|slaveof\) //p' "$conf" | tail -n 1)
    else
        replicaof=${REDIS_REPLICAOF:-}
        # 多主機部署（docker-compose.redis-node.yml）：三台用同一份設定，自己不是最初主節點就當副本
        if [ -n "${MASTER_IP:-}" ] && [ "$NODE_IP:$NODE_PORT" != "$MASTER_IP:$MASTER_PORT" ]; then
            replicaof="$MASTER_IP $MASTER_PORT"
        fi
    fi
    {
        [ -z "$replicaof" ] || echo "replicaof $replicaof"
        echo "masteruser replica"
        echo "masterauth $(secret_value redis_replication_password)"
        [ -z "${REDIS_ANNOUNCE_HOST:-}" ] || echo "replica-announce-ip $REDIS_ANNOUNCE_HOST"
        [ -z "${REDIS_ANNOUNCE_PORT:-}" ] || echo "replica-announce-port $REDIS_ANNOUNCE_PORT"
    } > "$conf.new"
    mv "$conf.new" "$conf"
    echo "start-redis.sh: role=${replicaof:+replica of }${replicaof:-master}"
    exec redis-server "$conf" --aclfile /tmp/users.acl "$@"
fi

exec redis-server --aclfile /tmp/users.acl "$@"
