# PostgreSQL 15 + Patroni（自動切換主庫）。只多裝 Patroni 與 pgBackRest，PostgreSQL 仍是官方 image 的版本。
# 兩個 image 的 Debian 版本必須相同（trixie），直接複製 Python 才能執行；升級 postgres image 時請一併確認。
FROM python:3.13-slim-trixie AS python
RUN pip install --no-cache-dir --disable-pip-version-check "patroni[etcd3]==4.1.6" "psycopg[binary]==3.2.13"

FROM postgres:15-trixie
COPY --from=python /usr/local/ /usr/local/
# pgBackRest：連續歸檔 WAL、備份、還原到任一時間點
RUN apt-get update && apt-get install -y --no-install-recommends pgbackrest && rm -rf /var/lib/apt/lists/*
COPY patroni.yml configure.py post-init.sh start-patroni.sh \
     backup_config.py backup.py restore.py start-restore-drill.sh /etc/patroni/
# 缺少共用函式庫時在建置階段就失敗，而不是啟動後才發現
RUN ldconfig && python3 -c "import ssl, patroni.dcs.etcd3, psycopg" && patroni --version && pgbackrest version
ENV PATRONICTL_CONFIG_FILE=/tmp/patroni/patroni.yml PGBACKREST_CONFIG=/tmp/patroni/pgbackrest.conf
ENTRYPOINT ["sh", "/etc/patroni/start-patroni.sh"]
CMD []
HEALTHCHECK NONE
