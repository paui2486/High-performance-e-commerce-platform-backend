#!/bin/sh
# 依 Docker secrets 產生 PgBouncer 的 userlist，再以 exec 啟動 pgbouncer（成為 PID 1，docker stop 時能正常收到 SIGTERM）。
#   postgres         app 與 order_expirer 使用；PgBouncer 以同一組密碼向 PostgreSQL 做 SCRAM 驗證，
#                    因此 userlist 必須存明文密碼（只存在容器的 /tmp，權限 0600）
#   pgbouncer_stats  pgbouncer_exporter 使用，只能執行 SHOW（stats_users）
set -eu

read_secret() {
    f="/run/secrets/$1"
    [ -s "$f" ] || { echo "start-pgbouncer.sh: secret $1 missing or empty" >&2; exit 1; }
    # 去掉檔尾換行；userlist 格式中雙引號以兩個雙引號跳脫
    tr -d '\n' < "$f" | sed 's/"/""/g'
}

umask 077
mkdir -p /tmp/pgbouncer
{
    printf '"postgres" "%s"\n' "$(read_secret postgres_password)"
    printf '"pgbouncer_stats" "%s"\n' "$(read_secret pgbouncer_stats_password)"
} > /tmp/pgbouncer/userlist.txt

# 每個 PgBouncer 使用自己的 HAProxy（兩條獨立的路徑，見 docker-compose.yml）
sed "s/host=haproxy /host=${HAPROXY_HOST:-haproxy} /" /etc/pgbouncer/pgbouncer.ini > /tmp/pgbouncer/pgbouncer.ini

exec pgbouncer /tmp/pgbouncer/pgbouncer.ini
