#!/bin/sh
# PostgreSQL 節點的啟動腳本：產生設定後以 postgres 使用者執行 Patroni（PID 1），由 Patroni 管理 PostgreSQL。
#
# 誰是主庫由 Patroni 依 etcd 中的 leader 決定，與容器名稱無關。資料目錄：
#   - 有資料：沿用（從舊版升級時，原本的主庫 / 副本 volume 都直接接手）。
#   - 空的：叢集還不存在時 initdb；已存在時從目前的節點複製一份。
#
# INITIAL_PRIMARY：第一次交給 Patroni 管理時由哪個節點當主庫。其他節點會先等它就緒，
# 避免從舊版升級時，副本或空節點搶先建立叢集。只在該節點第一次啟動時有效。
set -eu
: "${NODE_NAME:?}" "${NODE_HOST:?}" "${ETCD_HOSTS:?}" "${INITIAL_PRIMARY:?}"
PGDATA=/var/lib/postgresql/data
CONF=/tmp/patroni

mkdir -p "$PGDATA" "$CONF" /var/run/postgresql /var/lib/pgbackrest
chown postgres:postgres "$PGDATA" "$CONF" /var/run/postgresql /var/lib/pgbackrest
chmod 700 "$PGDATA" "$CONF"
( umask 077 && python3 /etc/patroni/configure.py > "$CONF/patroni.yml" )
( umask 077 && python3 /etc/patroni/backup_config.py > "$PGBACKREST_CONFIG" )
chown postgres:postgres "$CONF/patroni.yml" "$PGBACKREST_CONFIG"

# Patroni 接手過的資料目錄會有 patroni.dynamic.json
if [ "$NODE_NAME" != "$INITIAL_PRIMARY" ] && [ ! -e "$PGDATA/patroni.dynamic.json" ]; then
    echo "start-patroni.sh: 第一次啟動，等待叢集的主庫就緒"
    until gosu postgres patronictl list -f json 2>/dev/null | grep -q '"Role": "Leader"'; do sleep 1; done
fi

# 備份排程（backup.py）；異常結束時 10 秒後重新啟動，與 PostgreSQL 互不影響
( while :; do gosu postgres python3 /etc/patroni/backup.py serve || true; sleep 10; done ) &

exec gosu postgres patroni "$CONF/patroni.yml"
