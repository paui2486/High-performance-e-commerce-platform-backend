#!/bin/sh
# Redis Sentinel 啟動腳本：監控狀態 Redis 的主節點，掛掉時自動把副本升為主節點（README「狀態 Redis 高可用」）。
#
# 環境變數：
#   SENTINEL_MASTER_HOST / SENTINEL_MASTER_PORT   最初的主節點（只在第一次啟動使用）
#   SENTINEL_ANNOUNCE_HOST                        其他 Sentinel 連到這個 Sentinel 的位址
#   SENTINEL_PORT（26379）、SENTINEL_QUORUM（2）、SENTINEL_DOWN_AFTER_MS（5000）、SENTINEL_FAILOVER_TIMEOUT_MS（30000）
#
# /data/sentinel.conf 由 Sentinel 自己維護（目前主節點、epoch、已知的副本與其他 Sentinel），必須放在 volume：
# 遺失的話，重啟後會回頭監控「最初的」主節點。每次啟動只更新密碼與上面的參數。檔案含密碼明文，權限 0600。
#
# Sentinel 本身的帳號（與 Redis 節點分開的 ACL）：
#   default   管理員（redis_admin_password）；app 只能查主節點位置；exporter 只能讀狀態；sentinel 是 Sentinel 彼此之間用。
#   沒有密碼的連線一律 NOAUTH：能對 Sentinel 下指令的人，可以把主節點指到任何地方。
set -eu

secret_value() {
    f="/run/secrets/$1"
    if [ ! -s "$f" ]; then
        echo "start-sentinel.sh: secret $1 不存在或為空（$f），請先執行 docker/generate_secrets.sh" >&2
        exit 1
    fi
    v=$(cat "$f")
    printf '%s' "$v" | sed '$ s/\r*$//'
}

secret_hash() {
    v=$(secret_value "$1")
    printf '%s' "$v" | sha256sum | cut -d' ' -f1
}

NAME=state      # 與 app 的 REDIS_SENTINEL_MASTER 相同
CONNECTION='+ping +hello +client|setinfo +client|setname'
umask 077

cat > /tmp/users.acl <<ACL
user default on #$(secret_hash redis_admin_password) ~* &* +@all
user app on #$(secret_hash redis_app_password) resetkeys resetchannels -@all $CONNECTION +sentinel|masters
user exporter on #$(secret_hash redis_exporter_password) resetkeys resetchannels -@all $CONNECTION +info +sentinel|masters +sentinel|master +sentinel|replicas +sentinel|slaves +sentinel|sentinels +sentinel|ckquorum +sentinel|config
user sentinel on #$(secret_hash redis_sentinel_password) resetkeys resetchannels &__sentinel__:hello -@all $CONNECTION +publish +sentinel|is-master-down-by-addr
ACL

conf=/data/sentinel.conf
if [ ! -f "$conf" ]; then
    # 主機名稱：容器重建後 IP 會變，節點一律以名稱互相辨識。resolve-hostnames 必須在 monitor 之前
    cat > "$conf" <<CONF
sentinel resolve-hostnames yes
sentinel announce-hostnames yes
sentinel monitor $NAME ${SENTINEL_MASTER_HOST:?} ${SENTINEL_MASTER_PORT:-6379} ${SENTINEL_QUORUM:-2}
CONF
fi
sed -E "/^(port|dir|aclfile|user|sentinel announce-ip|sentinel announce-port|sentinel sentinel-user|sentinel sentinel-pass) /d;
        /^sentinel (auth-user|auth-pass|down-after-milliseconds|failover-timeout|parallel-syncs) /d" "$conf" > "$conf.new"
cat >> "$conf.new" <<CONF
port ${SENTINEL_PORT:-26379}
dir /data
aclfile /tmp/users.acl
sentinel announce-ip ${SENTINEL_ANNOUNCE_HOST:?}
sentinel announce-port ${SENTINEL_PORT:-26379}
sentinel sentinel-user sentinel
sentinel sentinel-pass $(secret_value redis_sentinel_password)
sentinel auth-user $NAME sentinel
sentinel auth-pass $NAME $(secret_value redis_sentinel_password)
sentinel down-after-milliseconds $NAME ${SENTINEL_DOWN_AFTER_MS:-5000}
sentinel failover-timeout $NAME ${SENTINEL_FAILOVER_TIMEOUT_MS:-30000}
sentinel parallel-syncs $NAME 1
CONF
mv "$conf.new" "$conf"

exec redis-server "$conf" --sentinel
