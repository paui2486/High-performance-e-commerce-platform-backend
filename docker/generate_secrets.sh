#!/bin/sh
# 產生 Docker secrets（docker/secrets/），docker compose 啟動前執行一次。
#
#   cd docker && ./generate_secrets.sh
#
# - 已存在的檔案不會覆寫（可重複執行；要換密碼請刪除該檔後重跑，並重啟相關服務）。
# - 從舊版 .env 升級：POSTGRES_PASSWORD、SECRET_KEY、JWT_SECRET_KEY、GRAFANA_ADMIN_PASSWORD 若在 .env 中有值，
#   會沿用該值（PostgreSQL 與 Grafana 的密碼只在資料目錄初始化時設定；JWT 金鑰沿用才不會讓所有人被登出）。
#   產生後請把這些項目從 .env 刪除。Redis 的 ACL 密碼一律重新產生。
# - 權限：目錄 0700（主機上只有擁有者能進入）、檔案 0444（容器內以非 root 執行的 app、Grafana、exporter 要能讀）。
#   Compose（非 Swarm）是把檔案以唯讀 bind mount 掛到 /run/secrets/，容器內看到的就是主機上的權限。
set -eu

cd "$(dirname "$0")"
DIR=secrets
ENV_FILE=.env

mkdir -p "$DIR"
chmod 700 "$DIR"

from_env() {
    [ -f "$ENV_FILE" ] || return 0
    sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1
}

write_secret() {
    name=$1 value=$2 origin=$3
    f="$DIR/$name"
    if [ -s "$f" ]; then
        echo "  保留   $name（已存在）"
        return
    fi
    ( umask 077 && printf '%s' "$value" > "$f" )
    chmod 444 "$f"
    echo "  建立   $name（$origin）"
}

random() { openssl rand -hex 32; }

secret() {
    name=$1 env_name=${2:-}
    if [ -n "$env_name" ]; then
        old=$(from_env "$env_name")
        case "$old" in
            ""|change-me*|your*) ;;                # 範例值不沿用
            *) write_secret "$name" "$old" "沿用 .env 的 $env_name"; return ;;
        esac
    fi
    write_secret "$name" "$(random)" "隨機產生"
}

echo "docker/secrets/"
secret postgres_password      POSTGRES_PASSWORD
secret secret_key             SECRET_KEY
secret jwt_secret_key         JWT_SECRET_KEY
secret grafana_admin_password GRAFANA_ADMIN_PASSWORD
secret redis_app_password
secret redis_exporter_password
secret redis_admin_password
secret redis_replication_password
secret redis_sentinel_password
secret pgbouncer_stats_password
secret replication_password
secret patroni_api_password
# ⚠️ 備份的加密金鑰：遺失就無法還原任何備份，請另外保存一份在這台主機以外的地方
secret backup_encryption_key

# 異地備份（S3 相容儲存）的存取金鑰，由外部提供。空檔 = 不使用（未設定 BACKUP_S3_BUCKET 時不會讀取）
for name in backup_s3_key backup_s3_key_secret; do
    if [ ! -e "$DIR/$name" ]; then
        ( umask 077 && : > "$DIR/$name" )
        chmod 444 "$DIR/$name"
        echo "  建立   $name（空白：啟用 S3 異地備份時才需要填入）"
    fi
done

# pgbouncer_exporter（沒有 shell）用 libpq 格式的 pgpass 檔讀密碼，連線字串裡就不必出現密碼
stats_pw=$(cat "$DIR/pgbouncer_stats_password")
pgpass="$DIR/pgbouncer_exporter_pgpass"
want="pgbouncer:6432:pgbouncer:pgbouncer_stats:$stats_pw
pgbouncer2:6432:pgbouncer:pgbouncer_stats:$stats_pw"
if [ ! -s "$pgpass" ] || [ "$(cat "$pgpass")" != "$want" ]; then
    rm -f "$pgpass"
    write_secret pgbouncer_exporter_pgpass "$want" "由 pgbouncer_stats_password 產生"
else
    echo "  保留   pgbouncer_exporter_pgpass（已存在）"
fi

# redis_exporter（scratch image，沒有 shell）只接受 JSON 格式的密碼檔：{"<redis URI>": "<password>"}
exporter_pw=$(cat "$DIR/redis_exporter_password")
map="$DIR/redis_exporter_password_map"
want=""
for target in redis:6379 redis_replica1:6379 redis_replica2:6379 redis_cache:6379 \
              redis_sentinel1:26379 redis_sentinel2:26379 redis_sentinel3:26379; do
    want="$want${want:+,}\"redis://$target\":\"$exporter_pw\""
done
want="{$want}"
if [ ! -s "$map" ] || [ "$(cat "$map")" != "$want" ]; then
    rm -f "$map"
    write_secret redis_exporter_password_map "$want" "由 redis_exporter_password 產生"
else
    echo "  保留   redis_exporter_password_map（已存在）"
fi

# Alertmanager 的 Slack incoming webhook（外部提供，無法自動產生）。不存在時建立空檔：
# 空檔 = 不送通知（告警仍可在 Alertmanager 查看）。填入 URL 後重啟 alertmanager 即啟用。
slack="$DIR/alertmanager_slack_webhook"
if [ ! -e "$slack" ]; then
    ( umask 077 && : > "$slack" )
    chmod 444 "$slack"
    echo "  建立   alertmanager_slack_webhook（空白：填入 Slack webhook URL 才會送出通知）"
elif [ -s "$slack" ]; then
    echo "  保留   alertmanager_slack_webhook（已設定）"
else
    echo "  保留   alertmanager_slack_webhook（空白：不送出通知）"
fi

# Watchdog（dead man's switch）的 ping URL（外部監控服務提供，例如 healthchecks.io）。不存在時建立空檔：
# 空檔 = 不送 Watchdog（告警管線故障時沒有人會知道）。填入 URL 後重啟 alertmanager 即啟用。
dms="$DIR/alertmanager_deadmansswitch_url"
if [ ! -e "$dms" ]; then
    ( umask 077 && : > "$dms" )
    chmod 444 "$dms"
    echo "  建立   alertmanager_deadmansswitch_url（空白：填入外部 dead man's switch 的 URL 才會送出 Watchdog）"
elif [ -s "$dms" ]; then
    echo "  保留   alertmanager_deadmansswitch_url（已設定）"
else
    echo "  保留   alertmanager_deadmansswitch_url（空白：不送出 Watchdog）"
fi

if [ -f "$ENV_FILE" ] && grep -qE '^(POSTGRES_PASSWORD|SECRET_KEY|JWT_SECRET_KEY|REDIS_PASSWORD|GRAFANA_ADMIN_PASSWORD)=' "$ENV_FILE"; then
    echo
    echo "⚠️  .env 仍有機密設定，請刪除這些行（compose 已改由 docker/secrets/ 提供）："
    grep -nE '^(POSTGRES_PASSWORD|SECRET_KEY|JWT_SECRET_KEY|REDIS_PASSWORD|GRAFANA_ADMIN_PASSWORD)=' "$ENV_FILE" | cut -d= -f1
fi
