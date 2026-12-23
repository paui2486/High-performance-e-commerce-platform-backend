#!/bin/sh
# 叢集第一次建立後由 Patroni 執行一次（$1 = 連線字串）。從備份建立時資料庫已存在，不做任何事。
#帳號 postgres / replicator 由 Patroni 建立。
set -eu
[ "$(psql -XAt -v ON_ERROR_STOP=1 -d "$1" -c "SELECT count(*) FROM pg_database WHERE datname = 'ecommerce'")" = 1 ] ||
    psql -X -v ON_ERROR_STOP=1 -d "$1" -c 'CREATE DATABASE ecommerce'
