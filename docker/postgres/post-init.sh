#!/bin/sh
# 全新叢集 initdb 之後由 Patroni 執行一次（$1 = 連線字串）。帳號 postgres / replicator 由 Patroni 建立。
set -eu
psql -X -v ON_ERROR_STOP=1 -d "$1" -c 'CREATE DATABASE ecommerce'
