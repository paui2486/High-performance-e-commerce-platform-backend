#!/bin/sh
# 計畫性切換狀態 Redis 的主節點（維護、升級、重啟主節點之前執行），不遺失已回應成功的寫入：
#
#   cd docker && docker compose exec redis_sentinel1 sh /usr/local/bin/planned-failover.sh
#
# 不要直接用 SENTINEL FAILOVER：它不會先停止舊主節點的寫入。新主節點產生後，舊主節點還會繼續收寫入約 1 秒，
# 這些寫入之後全部被丟棄（實測遺失 102 筆已回 200 的登出，WAIT 1 也擋不住：確認的是另一個也會被重新同步的副本）。
# 這裡先暫停寫入、等所有副本追上，才切換，並立刻把舊主節點降為副本。
set -eu
NAME=${1:-state}
SPORT=${SENTINEL_PORT:-26379}
REDISCLI_AUTH=$(cat /run/secrets/redis_admin_password)
export REDISCLI_AUTH

sentinel() { redis-cli -h "${SENTINEL_ANNOUNCE_HOST:-127.0.0.1}" -p "$SPORT" "$@"; }
master() { sentinel sentinel get-master-addr-by-name "$NAME" | tr '\n' ' ' | sed 's/ $//'; }
node() { addr=$1; shift; redis-cli -h "${addr% *}" -p "${addr#* }" "$@"; }

sentinel sentinel ckquorum "$NAME" | grep '^OK' || { echo "Sentinel 不足，取消" >&2; exit 1; }
old=$(master)
echo "目前主節點：$old"

# 保險：腳本中途失敗時恢復寫入；就算連腳本都被中斷，暫停也會在 10 秒後自動解除
trap 'node "$old" client unpause >/dev/null 2>&1 || true' EXIT
node "$old" client pause 10000 write >/dev/null

i=0
while :; do
    info=$(node "$old" info replication | tr -d '\r')
    offset=$(echo "$info" | sed -n 's/^master_repl_offset://p')
    total=$(echo "$info" | grep -c '^slave[0-9]*:' || true)
    synced=$(echo "$info" | grep -c "^slave[0-9]*:.*state=online,offset=$offset," || true)
    [ "$total" -gt 0 ] && [ "$synced" = "$total" ] && break
    i=$((i + 1))
    [ "$i" -lt 30 ] || { echo "副本 3 秒內沒有追上（$synced/$total），取消" >&2; exit 1; }
    sleep 0.1
done
echo "寫入已暫停，$synced 個副本已追上"

sentinel sentinel failover "$NAME" | grep -q '^OK' || { echo "Sentinel 拒絕切換，取消" >&2; exit 1; }
i=0
while new=$(master); [ "$new" = "$old" ]; do
    i=$((i + 1))
    [ "$i" -lt 60 ] || { echo "6 秒內沒有完成切換，取消" >&2; exit 1; }
    sleep 0.1
done
# Sentinel 約 10 秒後才會處理舊主節點，不等它
# shellcheck disable=SC2086
node "$old" replicaof $new >/dev/null
node "$old" config rewrite >/dev/null
echo "新主節點：$new（舊主節點已降為副本，可以維護）"
