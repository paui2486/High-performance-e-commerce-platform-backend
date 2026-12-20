#!/bin/sh
# 依 secret 是否有值決定啟用哪些通知管道，再以 exec 啟動 alertmanager（PID 1，能正常收到 SIGTERM）。
#   alertmanager_slack_webhook       空白 → 拿掉 BEGIN slack ~ END slack（告警只在 Alertmanager UI 可見）
#   alertmanager_deadmansswitch_url  空白 → 拿掉 BEGIN deadmansswitch ~ END deadmansswitch（Watchdog 不送出）
set -eu
src=/etc/alertmanager/alertmanager.yml
cfg=/tmp/alertmanager.yml
cp "$src" "$cfg"
if [ ! -s /run/secrets/alertmanager_slack_webhook ]; then
    echo "start-alertmanager.sh: secret alertmanager_slack_webhook is empty;" \
         "alerts are visible in Alertmanager but no notifications are sent" >&2
    sed -i '/# BEGIN slack/,/# END slack/d' "$cfg"
fi
if [ ! -s /run/secrets/alertmanager_deadmansswitch_url ]; then
    echo "start-alertmanager.sh: secret alertmanager_deadmansswitch_url is empty;" \
         "the Watchdog heartbeat is not sent, so a dead alerting pipeline will go unnoticed" >&2
    sed -i '/# BEGIN deadmansswitch/,/# END deadmansswitch/d' "$cfg"
fi
amtool check-config "$cfg"
exec /bin/alertmanager --config.file="$cfg" --storage.path=/alertmanager "$@"
