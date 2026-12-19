#!/bin/sh
# 串流複寫的唯讀副本（hot standby）。以 root 執行（官方 image 的 entrypoint 會再切成 postgres 使用者）。
#
# 每次啟動：
#   1. 以超級使用者連主庫，確保複寫帳號 replicator（密碼與 secret replication_password 同步）
#      與實體複寫 slot 存在。slot 讓主庫保留副本還沒收到的 WAL（上限 max_slot_wal_keep_size），
#      副本短暫停機後能接續串流，而不必重新 base backup。
#   2. 把 replicator 的密碼寫進 postgres 使用者的 ~/.pgpass：primary_conninfo 不含密碼，
#      資料目錄（postgresql.auto.conf）與 ps 都看不到。
#   3. 資料目錄是空的（第一次啟動，或刪掉 volume 重建）時，以 pg_basebackup 從主庫複製一份並建立 standby.signal。
#      只在這時建立 standby.signal：已被手動 promote 的副本重啟後不會被降回副本。
#   4. exec 官方 entrypoint 啟動 postgres（成為 PID 1，docker stop 時能收到 SIGTERM）。
#
# 重建副本：docker compose rm -sf postgres_replica && docker volume rm <project>_postgres_replica_data && docker compose up -d postgres_replica
set -eu

PGDATA=${PGDATA:-/var/lib/postgresql/data}
PRIMARY_HOST=${PRIMARY_HOST:-postgres_master}
PRIMARY_PORT=${PRIMARY_PORT:-5432}
SLOT=${REPLICATION_SLOT:-replica1}

read_secret() {
    f="/run/secrets/$1"
    [ -s "$f" ] || { echo "start-replica.sh: secret $1 missing or empty" >&2; exit 1; }
    tr -d '\n' < "$f"
}

REPL_PW=$(read_secret replication_password)

echo "start-replica.sh: waiting for primary $PRIMARY_HOST:$PRIMARY_PORT"
until pg_isready -q -h "$PRIMARY_HOST" -p "$PRIMARY_PORT"; do sleep 1; done

# 1. 複寫帳號與 slot（冪等）。密碼以 psql 變數帶入、%L 跳脫，不拼進 shell 字串
PGPASSWORD=$(read_secret postgres_password) psql -X -q -o /dev/null -v ON_ERROR_STOP=1 \
    -h "$PRIMARY_HOST" -p "$PRIMARY_PORT" -U postgres -d postgres \
    -v repl_pw="$REPL_PW" -v slot="$SLOT" <<'SQL'
-- ALTER ROLE … PASSWORD 的語句文字含明文密碼：這個 session 不記錄到 pg_stat_statements 與 log
SET pg_stat_statements.track_utility = off;
SET log_statement = 'none';
SET log_min_error_statement = 'panic';
SET log_min_duration_statement = -1;
SELECT 'CREATE ROLE replicator WITH LOGIN REPLICATION'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'replicator') \gexec
SELECT format('ALTER ROLE replicator WITH LOGIN REPLICATION PASSWORD %L', :'repl_pw') \gexec
SELECT pg_create_physical_replication_slot(:'slot')
WHERE NOT EXISTS (SELECT 1 FROM pg_replication_slots WHERE slot_name = :'slot');
SQL

# 2. ~/.pgpass（libpq 格式：: 與 \ 要跳脫；權限必須是 0600，否則 libpq 會忽略）
PGHOME=$(getent passwd postgres | cut -d: -f6)
esc_pw=$(printf '%s' "$REPL_PW" | sed 's/[\\:]/\\&/g')
( umask 077 && printf '%s:%s:replication:replicator:%s\n' "$PRIMARY_HOST" "$PRIMARY_PORT" "$esc_pw" > "$PGHOME/.pgpass" )
chown postgres:postgres "$PGHOME/.pgpass"

# 3. 第一次啟動：base backup
if [ ! -s "$PGDATA/PG_VERSION" ]; then
    echo "start-replica.sh: empty data directory, running pg_basebackup from $PRIMARY_HOST (slot $SLOT)"
    mkdir -p "$PGDATA"
    chown postgres:postgres "$PGDATA"
    chmod 700 "$PGDATA"
    # 失敗時 pg_basebackup 會清掉已複製的檔案，下次啟動重新來過
    gosu postgres pg_basebackup -h "$PRIMARY_HOST" -p "$PRIMARY_PORT" -U replicator -w \
        -D "$PGDATA" -X stream -S "$SLOT" --checkpoint=fast
    gosu postgres touch "$PGDATA/standby.signal"
    echo "start-replica.sh: base backup done"
fi

# 4. 啟動。primary_conninfo 不含密碼（由 ~/.pgpass 提供）
exec docker-entrypoint.sh postgres \
    -c primary_conninfo="host=$PRIMARY_HOST port=$PRIMARY_PORT user=replicator application_name=$SLOT" \
    -c primary_slot_name="$SLOT" \
    "$@"
