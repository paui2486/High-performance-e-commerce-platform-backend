# PostgreSQL 15 + Patroni（自動切換主庫）。只多裝 Patroni，PostgreSQL 仍是官方 image 的版本。
# 兩個 image 的 Debian 版本必須相同（trixie），直接複製 Python 才能執行；升級 postgres image 時請一併確認。
FROM python:3.13-slim-trixie AS python
RUN pip install --no-cache-dir --disable-pip-version-check "patroni[etcd3]==4.1.6" "psycopg[binary]==3.2.13"

FROM postgres:15-trixie
COPY --from=python /usr/local/ /usr/local/
COPY patroni.yml configure.py post-init.sh start-patroni.sh /etc/patroni/
# 缺少共用函式庫時在建置階段就失敗，而不是啟動後才發現
RUN ldconfig && python3 -c "import ssl, patroni.dcs.etcd3, psycopg" && patroni --version
ENV PATRONICTL_CONFIG_FILE=/tmp/patroni/patroni.yml
ENTRYPOINT ["sh", "/etc/patroni/start-patroni.sh"]
CMD []
HEALTHCHECK NONE
