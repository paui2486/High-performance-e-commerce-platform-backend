#!/bin/bash
# ============================================================================
# 初始化部署設定
# ============================================================================
# 使用方法：bash generate_env.sh
#
# 機密（SECRET_KEY、JWT_SECRET_KEY、PostgreSQL / Redis / Grafana 密碼）已改用 Docker secrets：
#   docker/secrets/*   由 docker/generate_secrets.sh 產生（不覆寫既有檔案，可重複執行）
#   docker/.env        只放一般設定（從 .env.example 複製）
# 原本把密碼寫進 .env 的做法會讓密碼出現在容器環境變數（docker inspect 看得到），已停用。
# ============================================================================
set -e
cd "$(dirname "$0")/docker"

if [ ! -f .env ]; then
    cp .env.example .env
    echo "✓ 已建立 docker/.env（一般設定，可依需要修改）"
fi

./generate_secrets.sh
