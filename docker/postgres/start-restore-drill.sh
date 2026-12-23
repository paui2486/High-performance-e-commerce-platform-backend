#!/bin/sh
# pg_restore_drill 容器：定期把備份還原出來檢查（restore.py）。備份庫以唯讀掛載。
set -eu
WORK=/var/lib/restore-drill
mkdir -p "$WORK" /tmp/patroni
chown postgres:postgres "$WORK" /tmp/patroni
chmod 700 "$WORK" /tmp/patroni
( umask 077 && python3 /etc/patroni/backup_config.py > "$PGBACKREST_CONFIG" )
chown postgres:postgres "$PGBACKREST_CONFIG"
exec gosu postgres python3 /etc/patroni/restore.py serve
