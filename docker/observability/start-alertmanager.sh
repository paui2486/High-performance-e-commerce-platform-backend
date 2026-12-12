#!/bin/sh
# 依 Slack webhook secret 是否有值決定是否啟用通知，再以 exec 啟動 alertmanager（PID 1，能正常收到 SIGTERM）。
set -eu
src=/etc/alertmanager/alertmanager.yml
cfg=/tmp/alertmanager.yml
if [ -s /run/secrets/alertmanager_slack_webhook ]; then
    cp "$src" "$cfg"
else
    echo "start-alertmanager.sh: secret alertmanager_slack_webhook is empty;" \
         "alerts are visible in Alertmanager but no notifications are sent" >&2
    sed '/# BEGIN slack/,/# END slack/d' "$src" > "$cfg"
fi
amtool check-config "$cfg"
exec /bin/alertmanager --config.file="$cfg" --storage.path=/alertmanager "$@"
