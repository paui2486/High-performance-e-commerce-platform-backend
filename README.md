# 🛒 高流量電商平台後端系統

## 快速開始

### 方式一：Docker Compose 部署（推薦）

1. 進入 docker 目錄，建立一般設定與機密：
```bash
cd docker
cp .env.example .env        # 一般設定（限流豁免、log 等級…），不放密碼
./generate_secrets.sh       # 產生 docker/secrets/*（Docker secrets；已存在的不覆寫）
```
機密以 Docker secrets 掛在容器的 `/run/secrets/`，app 以 `<名稱>_FILE` 讀取，不會出現在環境變數與 `docker inspect`。
從舊版（密碼寫在 `.env`）升級：直接執行 `./generate_secrets.sh`，會沿用 `.env` 中的 PostgreSQL 密碼與 JWT / SECRET 金鑰
（資料庫不必改密碼、使用者不會被登出），完成後依提示刪除 `.env` 中的機密。

2. 啟動所有服務：
```bash
docker-compose up -d
```

3. 建立資料表（首次部署）：
```bash
docker-compose exec app1 alembic upgrade head
```
app 經 PgBouncer 連資料庫，migration 則以 `DATABASE_MIGRATION_HOST` 經 HAProxy 連主庫（不經 PgBouncer）。
**從舊版升級**：先跑 `alembic upgrade head`（0006 把 `plan_cache_mode`、0007 把 `jit = off` 改設在資料庫層），再 `docker-compose restart pgbouncer`，讓既有的 server 連線重建後套用。
`ALTER DATABASE` 只對之後新建的連線生效；PgBouncer 若在 migration 之前就連上，它的連線仍是舊設定。
啟動時 app 會抽查一條連線，設定不對就在 log 留 warning。
**升級到拆單版（migration 0008）**：`POST /orders/` 的回應改為「結帳 + 依賣家拆出的訂單陣列」（不相容變更，見 `api_documentation.md`「結帳與拆單」），
client 需同步更新。0008 為每筆既有訂單建立一筆對應的結帳並回填 `seller_id`（實測 10 萬筆訂單 6.3 秒，索引以 `CONCURRENTLY` 建立）；
請在離峰執行，期間不要下單。

4. 訪問：
- API 文件: http://localhost/docs
- 健康檢查: http://localhost/health（liveness）、http://localhost/health/ready（readiness，檢查 DB 與 Redis；另回報唯讀副本狀態）

5.（選用）啟動監控堆疊：Prometheus + Grafana + exporters + 集中式 log（Loki + Alloy）
```bash
docker-compose -f docker-compose.yml -f docker-compose.observability.yml up -d
docker-compose exec postgres_master sh -c 'PGPASSWORD="$(cat /run/secrets/postgres_password)" psql -h haproxy -p 5000 -U postgres -d ecommerce -c "CREATE EXTENSION IF NOT EXISTS pg_stat_statements"'
```
- Grafana: http://localhost:3000（admin / `docker/secrets/grafana_admin_password`），內建「E-commerce Backend Overview」dashboard
  （密碼只在 Grafana 第一次初始化時套用；既有部署改密碼：`docker-compose exec grafana grafana cli admin reset-admin-password "$(cat secrets/grafana_admin_password)"`）
- Prometheus: http://localhost:9090（告警規則：`docker/observability/alerts.yml`）
- Alertmanager: http://localhost:9093（通知、靜音；設定見下方「告警通知」）
- Loki: http://localhost:3100（log 查詢 API；平常從 Grafana 的 Explore 或「E-commerce Logs」dashboard 查）、Alloy UI: http://localhost:12345
- 只綁定 127.0.0.1；app 的 `/metrics` 不經 nginx 對外

### 限流與 log 設定

| 環境變數 | 預設 | 說明 |
|---|---|---|
| `RATE_LIMIT_ENABLED` | `true` | 應用層限流開關 |
| `RATE_LIMIT_EXEMPT_CIDRS` | 空 | 不受應用層限流的網段（例：壓測機）；nginx 層豁免設定在 `docker/nginx-ratelimit-exempt.conf` |
| `LOG_LEVEL` | `INFO` | |
| `LOG_FORMAT` | `json` | `json` 或 `text` |
| `ACCESS_LOG` | `false` | 每個請求一行 app access log（慢請求與 5xx 永遠記錄）；高流量下開啟約降低 6–24% 吞吐量 |
| `SLOW_REQUEST_MS` | `500` | 慢請求門檻 |
| `REDIS_SOCKET_TIMEOUT` | `0.5` | Redis 指令逾時（秒） |
| `REDIS_HOST` | `localhost` | **狀態 Redis**（token 黑名單、限流）。必須設 `maxmemory-policy noeviction` |
| `REDIS_SENTINELS` | 空 | 狀態 Redis 高可用：Sentinel 位址 `host:port,host:port`。設定後不使用 `REDIS_HOST`（見「狀態 Redis 高可用」）；docker compose 預設已啟用 |
| `REDIS_CACHE_HOST` | 同 `REDIS_HOST` | **快取 Redis**（使用者快取）。可設 `allkeys-lru`；docker compose 預設為 `redis_cache` |
| `USER_LOCAL_CACHE_TTL` | `5` | 已登入請求的使用者資料在每個 worker 記憶體快取的秒數（0 = 停用）。命中時每個請求只剩一條 Redis 指令（黑名單）。登出、管理員停用帳號 / 改角色不受影響，立即生效 |
| `USER_LOCAL_CACHE_MAX` | `10000` | 每個 worker 最多快取幾個使用者，滿了先淘汰最舊的 |

### 未付款訂單逾時取消

下單即扣庫存；`order_expirer` 服務（`python -m app.jobs.expire_orders`）定期取消逾時未付款的訂單並歸還庫存。
升級既有資料庫時先執行 `alembic upgrade head`（0003 以 `CREATE INDEX CONCURRENTLY` 建立部分索引，不鎖表）。

| 環境變數 | 預設 | 說明 |
|---|---|---|
| `ORDER_PAYMENT_TIMEOUT_MINUTES` | `30` | 付款期限。**API 與 `order_expirer` 必須相同**（compose 已共用同一個變數） |
| `ORDER_EXPIRY_INTERVAL_SECONDS` | `30` | 掃描間隔 |
| `ORDER_EXPIRY_BATCH_SIZE` | `200` | 每筆交易處理的訂單數 |
| `ORDER_EXPIRY_SWEEP_TIMEOUT_SECONDS` | `60` | 單輪上限；DB 卡住時放棄本輪、下輪重試 |
| `ORDER_EXPIRER_METRICS_PORT` | `9101` | job 的 Prometheus metrics |

手動補跑一輪：`docker-compose run --rm order_expirer python -m app.jobs.expire_orders --once`

### 壓測

壓測時疊加 `docker-compose.loadtest.yml`，豁免壓測來源的兩層限流；結束後不帶此檔重新 up 即恢復：
```bash
docker-compose -f docker-compose.yml -f docker-compose.loadtest.yml up -d   # 壓測模式
docker-compose -f docker-compose.yml up -d app1 app2 nginx order_expirer     # 恢復正式設定
```

> PostgreSQL 與 Redis 不對外發布 port。需要從主機連線（psql、redis-cli、本機 uvicorn）時：
> ```bash
> docker-compose -f docker-compose.yml -f docker-compose.dev.yml up -d   # 只綁 127.0.0.1
> REDISCLI_AUTH="$(cat secrets/redis_admin_password)" redis-cli ping
> ```

### 商品快取與分頁

- 商品列表請用 keyset 分頁：第一頁不帶參數，之後帶入回應標頭 `X-Next-Cursor`（沒有這個標頭表示最後一頁）。`skip` 仍可用，但上限 10,000，詳見 `api_documentation.md`。
- 商品詳情與列表快取在快取 Redis（`app/services/product_cache.py`）。賣家修改、下單、取消訂單在 commit 後立即失效；列表最多舊 10 秒。購物車與結帳一律以 DB 為準。

| 環境變數 | 預設 | 說明 |
|---|---|---|
| `PRODUCT_CACHE_ENABLED` | `true` | 關閉時每次查 DB（排查問題用） |
| `PRODUCT_CACHE_TTL` | `30` | 詳情 TTL（秒），寫入時會主動失效，TTL 只是兜底 |
| `PRODUCT_NEGATIVE_TTL` | `10` | 不存在 / 已下架商品的 404 快取 |
| `PRODUCT_LIST_CACHE_TTL` | `10` | 列表 TTL，不主動失效 |
| `CART_MAX_ITEMS` | `100` | 每個購物車最多幾種商品，超過回 400（已在車內的商品仍可累加數量） |

### 資料庫連線池（PgBouncer）

app 與背景 job 都經兩個 PgBouncer 連 PostgreSQL（transaction pooling，`docker/pgbouncer/pgbouncer.ini`）：

```
app worker × N（各自的 SQLAlchemy pool） ─┬→ pgbouncer  → haproxy  ─┬→ PostgreSQL（每個 PgBouncer 約 20 條，硬上限 40）
                                          └→ pgbouncer2 → haproxy2 ─┘
```

- **兩條獨立的路徑**，平常各分擔一半。任一個 PgBouncer 或 HAProxy 停止或卡住時，app 自動改走另一條，恢復後逐步移回（`app/db_endpoints.py`）。
  `DATABASE_WRITE_HOST`、`DATABASE_REPLICA_HOST`、`DATABASE_MIGRATION_HOST` 以逗號列出多個 host；只填一個就是原本的單一路徑。

  | 其中一條路徑 | 影響（持續下單，訂單零遺失、零重複） |
  |---|---|
  | PgBouncer 停止 | 1 個 503；個別請求最慢 3 秒 |
  | HAProxy 停止 | 9 個 503，都在 0.1 秒內 |
  | PgBouncer / HAProxy 卡住（行程還在但不回應） | 走該路徑的請求等 2–3 秒後改道；同一個熱門商品的下單最多停 5 秒 |

  卡住時多等的那幾秒，是資料庫在等進行到一半的交易放開庫存鎖（`idle_in_transaction_session_timeout: 5s`）。
  手動用 `psql` 開交易、中途會停頓超過 5 秒時，請先執行 `SET idle_in_transaction_session_timeout = 0`。
- 擴充 app 容器或 worker 不再受 PostgreSQL `max_connections`（100）限制。實測 4 個 app 容器時，直連會打滿 100 條連線、出現大量 `too many clients`；經 PgBouncer 0 筆連線錯誤，PostgreSQL 最多 28 條連線。
- transaction pooling 下每筆交易可能換到不同的 server 連線，**不能依賴 session 狀態**：`SET`（請用 `SET LOCAL` 或資料庫層設定）、advisory lock、`LISTEN`、`WITH HOLD` cursor。prepared statement 由 PgBouncer 處理（`max_prepared_statements`）。
- 監控：`pgbouncer_exporter`（唯讀統計帳號 `pgbouncer_stats`）；告警 `PgBouncerDown`、`HAProxyDown`（只剩一條路徑）、`DatabasePathFailed`（app 已停用某條路徑）、`DatabaseAllPathsDown`（全部中斷，critical）、`PgBouncerClientsWaiting`。
- 查看即時狀態：`docker-compose exec pgbouncer sh -c 'PGPASSWORD="$(cat /run/secrets/pgbouncer_stats_password)" psql -h 127.0.0.1 -p 6432 -U pgbouncer_stats pgbouncer -c "show pools"'`
- 調整 `default_pool_size` 時要讓兩個 PgBouncer 的 `max_db_connections` 總和加上 exporter 與維運連線後，仍小於 PostgreSQL 的 `max_connections`。

### Redis circuit breaker

Redis「卡住」（不回應而不是拒絕連線）時，每條指令都要等滿 `REDIS_SOCKET_TIMEOUT`（0.5 秒）才失敗。
每個 Redis client 各有一個 breaker（`app/redis_breaker.py`，每個 worker 各自計算）：連續失敗達門檻就開啟，這段時間內不連 Redis、直接走原本的故障分支。限流、帳號鎖定、快取 fail-open，token 黑名單 fail-closed 回 503。之後只放一個探測請求，探測成功才恢復。

| 環境變數 | 預設 | 說明 |
|---|---|---|
| `REDIS_BREAKER_ENABLED` | `true` | |
| `REDIS_BREAKER_FAILURE_THRESHOLD` | `5` | 連續幾次連線失敗 / 逾時就開啟。Redis 回錯誤（NOPERM、NOSCRIPT…）不算 |
| `REDIS_BREAKER_RESET_SECONDS` | `5` | 開啟多久後放一個探測請求 |

指標：`redis_circuit_state{redis}`（0 關、1 半開、2 開）、`redis_circuit_opened_total`、`redis_circuit_rejected_total`；告警 `RedisCircuitOpen`。
breaker 開啟期間，各元件「Redis 不可用」的 warning 不再每個請求輸出一筆，只記錄 breaker 的開啟與恢復。

### 狀態 Redis 高可用（Sentinel）

狀態 Redis 停止時，所有已登入請求、登出、refresh、秒殺都會回 503，所以部署為 1 主 2 副本 + 3 個 Sentinel，主節點故障時自動切換。
快取 Redis 不需要：掛掉時自動改查 DB。

| 情境 | 結果（實測，持續流量約 380 req/s，報告 §7.34） |
|---|---|
| 主節點被殺 / 主機停止 / 卡住不回應 | 約 7–8 秒 503 後自動恢復，已回成功的登出、refresh、秒殺零遺失 |
| 計畫性切換（`planned-failover.sh`） | 約 2 秒，零遺失 |
| 故障的舊主節點回來 | 約 10 秒內自動變成副本；這段時間它拒絕寫入 |
| 少 1 個副本，或少 1 個 Sentinel | 服務不受影響，仍可自動切換 |
| 2 個副本都沒了 | 主節點拒絕寫入：登出、refresh、秒殺回 503；已登入請求正常 |
| 少 2 個 Sentinel | 服務不受影響，但主節點再故障時**不會**自動切換 |

- **維護主節點前先做計畫性切換**（重啟、升級、`docker compose up -d` 會重建 redis 時）：

  ```bash
  cd docker
  docker compose exec redis_sentinel1 sh /usr/local/bin/planned-failover.sh
  ```

  不要直接下 `SENTINEL FAILOVER`：舊主節點會繼續收寫入約 1 秒，之後全部丟棄（實測遺失 102 筆已回 200 的登出）。
- **查目前主節點**：`docker compose exec redis_sentinel1 sh -c 'REDISCLI_AUTH="$(cat /run/secrets/redis_admin_password)" redis-cli -p 26379 sentinel get-master-addr-by-name state'`。
  切換後主節點不一定是名為 `redis` 的容器。
- **登出 / refresh 的寫入等 1 個副本確認**（`WAIT 1`，約多 0.1 ms）。登出等不到確認回 503（可重試）；refresh 只記錄，因為舊 token 已註銷，回 503 會讓使用者被迫重新登入。
- **角色存在各節點的 volume**（`/data/redis-state.conf`、`/data/sentinel.conf`，含密碼明文、權限 0600），重啟不會退回最初的主從關係。

| 環境變數 | 預設 | 說明 |
|---|---|---|
| `REDIS_SENTINEL_MASTER` | `state` | 主節點群組名稱，與 `docker/redis/start-sentinel.sh` 相同 |
| `REDIS_SENTINEL_USERNAME` / `REDIS_SENTINEL_PASSWORD` | 空 | Sentinel 的帳號；compose 使用 `app`，只能查詢主節點，不能更改 |
| `REDIS_WAIT_REPLICAS` | `0`（compose 為 `1`） | 黑名單寫入等幾個副本確認；單機模式必須為 0 |
| `REDIS_WAIT_TIMEOUT_MS` | `300` | 最多等多久，須小於 `REDIS_SOCKET_TIMEOUT` |

告警：`StateRedisFailover`（已切換）、`StateRedisNoMaster`、`StateRedisMultipleMasters`、`StateRedisNodeDown`、`StateRedisNoReplica`、`StateRedisReplicaMissing`、`StateRedisReplicationLag`、`RedisSentinelDown`、`RedisSentinelNoQuorum`、`RedisWriteNotReplicated`。

**從單機版升級**：`./generate_secrets.sh`（新增 2 個密碼）→ `docker compose up -d`。原本的 `redis` 成為最初的主節點，資料保留。

#### 分散到 3 台主機

主 compose 把所有節點放在同一台主機，只能容忍單一容器故障，**主機故障時仍會全部停止**。正式環境用 `docker-compose.redis-node.yml`，每台主機跑 1 個 Redis + 1 個 Sentinel：

1. 把 `docker/redis/`、`docker/docker-compose.redis-node.yml` 與 `docker/secrets/redis_*_password` 複製到 3 台主機（密碼必須相同）。
2. 防火牆：6379、26379 只開放給這 3 台與 app 主機。流量未加密，請走內網或 VPN。
3. 先在最初的主節點、再到另外兩台執行（`MASTER_IP` 三台相同，`NODE_IP` 為各自的內網 IP）：

   ```bash
   NODE_IP=10.0.0.11 MASTER_IP=10.0.0.11 docker compose -p redis-ha -f docker-compose.redis-node.yml up -d
   ```

4. app 主機的 `.env` 設定 `REDIS_SENTINELS=10.0.0.11:26379,10.0.0.12:26379,10.0.0.13:26379`，並且不啟動本機的節點：

   ```bash
   docker compose up -d --scale redis=0 --scale redis_replica1=0 --scale redis_replica2=0 \
     --scale redis_sentinel1=0 --scale redis_sentinel2=0 --scale redis_sentinel3=0
   ```

   這是新的空 Redis：切換時已登出的 token 會重新生效，請同時更換 `JWT_SECRET_KEY`（所有人重新登入），並避開進行中的秒殺。
5. 監控：修改 `docker/observability/prometheus.yml` 的 `redis_state` targets，並在 `generate_secrets.sh` 的 exporter 位址清單加入這些 IP。
6. 計畫性切換：`docker compose -p redis-ha -f docker-compose.redis-node.yml exec sentinel sh /usr/local/bin/planned-failover.sh`（同樣要帶 `NODE_IP`、`MASTER_IP`）。

### 告警通知（Alertmanager）

Prometheus 觸發的告警交給 Alertmanager（`docker/observability/alertmanager.yml`）處理：
- **分組**：同一條規則、同一嚴重度合併成一則通知。
- **節奏**：critical 等 10 秒、每小時提醒；warning 等 30 秒、每 4 小時提醒。解除時也會通知。
- **抑制**：根因觸發時不送下游告警，例如 `RedisCircuitOpen` 時不送 `RedisErrors`，`DatabaseAllPathsDown` 時不送 DB 連線池 / 5xx / 延遲告警。

啟用 Slack 通知：
```bash
cd docker
printf '%s' 'https://hooks.slack.com/services/XXX/YYY/ZZZ' > secrets/alertmanager_slack_webhook   # 檔案權限維持 0444
docker-compose -f docker-compose.yml -f docker-compose.observability.yml up -d --force-recreate alertmanager
```
- 檔案是空的（`generate_secrets.sh` 預設）時不送通知，告警仍可在 http://localhost:9093 查看與靜音，log 會提示。
- 維修時先靜音，避免吵醒值班：`docker-compose exec alertmanager amtool silence add alertname=PgBouncerDown --duration=1h --comment=維修 --alertmanager.url=http://localhost:9093`
- 告警管線本身也有監控：`AlertmanagerDown`、`AlertmanagerNotificationsFailing`（webhook 失效）、`LogAlertsNotDelivered`（Loki 的 log 告警送不到 Alertmanager）。
  但 Prometheus 或 Alertmanager 自己掛掉時，這些告警也送不出去，所以另外需要下面的 Watchdog。

#### 告警系統的存活監控（Watchdog / dead man's switch）

告警系統掛掉時不會有任何通知，看起來反而「一切正常」。`Watchdog` 是一條永遠觸發的告警，Alertmanager 約每 90 秒把它
以 webhook 送到**外部**的 dead man's switch 服務（不送 Slack）；外部服務超過時間沒收到，就由它通知值班。
涵蓋：Prometheus 停機 / 無法評估規則、Alertmanager 停機、Alertmanager 對外網路中斷、整台主機停機。

以 [healthchecks.io](https://healthchecks.io) 為例（Opsgenie Heartbeat、Better Stack 等接受 HTTP ping 的服務皆可）：
1. 建立 check：Period **2 分鐘**、Grace **5 分鐘**，在該服務設定通知管道（Email / Slack / 電話）。
2. 把 ping URL 寫入 secret，重建 alertmanager：
   ```bash
   cd docker
   printf '%s' 'https://hc-ping.com/<uuid>' > secrets/alertmanager_deadmansswitch_url   # 檔案權限維持 0444
   docker-compose -f docker-compose.yml -f docker-compose.observability.yml up -d --force-recreate alertmanager
   ```
- 檔案是空的（`generate_secrets.sh` 預設）時不送 Watchdog，啟動 log 會提示。
- 偵測時間：Prometheus 停機後，Alertmanager 仍保留最後一次收到的 Watchdog 約 4 分鐘（實測最後一次 ping 在停機後 3 分 22 秒），
  加上外部服務的 Period + Grace，約 **10 分鐘**內收到通知。Alertmanager 或主機停機時 ping 立即停止，約 7 分鐘。
- 不送 resolved：Prometheus 停機後 Alertmanager 會把 Watchdog 標成 resolved，若也送出，外部服務會誤以為還活著。
- Watchdog 永遠顯示在 Alertmanager / Prometheus 的 Alerts 頁面，屬正常現象。不要靜音它（靜音 = 外部服務會告警）。

### PostgreSQL 高可用（Patroni 自動切換主庫）

3 個 PostgreSQL 節點（1 主庫 + 2 副本）由 Patroni 管理，誰是主庫記錄在 3 個 etcd。主庫故障時自動由副本接手，不需要人工處理：

```
app → PgBouncer ×2 → HAProxy ×2 :5000 → 目前的主庫 ──同步複寫（任一副本落盤才算成功）──→ 2 個副本
                                :5001 → 副本（商品列表 / 搜尋）
```

⚠️ `postgres_master`、`postgres_replica`、`postgres_replica2` 只是節點名稱，**不代表目前的角色**。要連主庫請經 `haproxy:5000` 或 `haproxy2:5000`。

實測寫入中斷時間（持續下單流量，逐筆核對訂單與庫存，全部零遺失、零重複）：

| 情境 | 寫入中斷 |
|---|---|
| 計畫性切換（`patronictl switchover`） | 2.3 秒 |
| 主庫正常停止（`docker stop`） | 4.2 秒 |
| PostgreSQL 程序當掉（容器還在） | 2.1 秒 |
| 主庫容器突然消失 / 卡住 | 21–22 秒（Patroni 的 ttl 20 秒是允許的最小值） |

中斷期間：商品瀏覽由副本繼續回應；需要寫入的請求回 503 + `Retry-After: 1`，client 以同一個 `Idempotency-Key` 重試即可，不會重複下單。

**日常操作**（任一節點都能執行）：

```bash
docker-compose exec postgres_master patronictl list                                   # 目前狀態
docker-compose exec postgres_master patronictl switchover ecommerce                   # 計畫性切換（維護主機前）
docker-compose exec postgres_master patronictl reinit ecommerce postgres_replica      # 刪除並重建該副本
docker-compose exec postgres_master patronictl edit-config -p log_min_duration_statement=500   # 改 PostgreSQL 參數（-s 改 Patroni 設定）
docker-compose exec postgres_master patronictl pause                                  # 維護期間暫停自動切換，結束後 resume
```

- 改設定請用 `edit-config`：`docker/postgres/patroni.yml` 的 `bootstrap` 區塊只在叢集第一次建立時使用。
- 舊主庫恢復後自動成為副本（`pg_rewind`），不需要處理。
- 兩個副本都停止時，主庫自動改為非同步並繼續接受寫入（實測卡 3.3 秒）；此時主庫若也故障會遺失資料，且無法切換（告警 `PostgresNoSyncStandby`）。
- 同步複寫剛恢復的幾秒內主庫又故障，Patroni 不會切換，而是等舊主庫回來：它無法確認副本的資料是完整的。
- etcd 全部停止時主庫繼續服務（`failsafe_mode`，實測 28 秒 0 失敗），但這段期間不會自動切換。

**從舊版升級**（建議先備份；停機約 10 秒，不含 build image）：

```bash
cd docker
docker-compose exec -T postgres_master pg_dump -U postgres -Fc ecommerce > backup.dump
./generate_secrets.sh                 # 新增 patroni_api_password
docker-compose build
docker-compose up -d                  # 沿用原本的資料；postgres_replica2 自動複製一份
docker-compose restart pgbouncer pgbouncer2      # 改連 HAProxy
```

**監控**：dashboard「PostgreSQL HA」兩格；告警 `PostgresNoPrimary`、`PostgresMultiplePrimaries`、`PostgresFailover`、`PostgresNodeDown`、
`PostgresNoSyncStandby`、`PostgresReplicaNotStreaming`、`PatroniPaused`、`EtcdMemberDown`、`EtcdNoQuorum`、`HAProxyDown`、`HAProxyNoPrimary`。

#### 分散到 3 台主機（PostgreSQL）

主 compose 把所有節點放在同一台主機，只能容忍單一容器故障，**主機故障時仍會全部停止**。正式環境用 `docker-compose.postgres-node.yml`，每台主機跑 1 個 PostgreSQL + 1 個 etcd：

1. 把 `docker/postgres/`、`docker/docker-compose.postgres-node.yml` 與 `docker/secrets/{postgres_password,replication_password,patroni_api_password,backup_encryption_key,backup_s3_key,backup_s3_key_secret}` 複製到 3 台主機（密碼必須相同）。
2. 防火牆：etcd 的 2379、2380 **只開放給這 3 台**（沒有密碼，能寫入就能指定主庫）；5432、8008 另開放給 app 主機，2381、9854（只有 metrics）給 Prometheus。流量未加密，請走內網或 VPN。
3. 3 台各自執行（`PGn_HOST` 三台相同）：

   ```bash
   BACKUP_S3_BUCKET=<bucket> NODE_NAME=pg1 NODE_IP=10.0.0.21 PG1_HOST=10.0.0.21 PG2_HOST=10.0.0.22 PG3_HOST=10.0.0.23 \
     docker compose -p postgres-ha -f docker-compose.postgres-node.yml up -d --build
   ```

4. 這是新的空叢集：停止 app 後，以 `pg_dump` / `pg_restore` 把資料搬到新主庫。
5. app 主機的 `.env` 設定 `PG1_HOST`、`PG2_HOST`、`PG3_HOST`、`BACKUP_LOCAL=false` 與相同的 `BACKUP_S3_*`（還原演練在這台執行），並且不啟動本機的節點：

   ```bash
   docker compose up -d --scale postgres_master=0 --scale postgres_replica=0 --scale postgres_replica2=0 \
     --scale etcd1=0 --scale etcd2=0 --scale etcd3=0
   ```

6. 監控：修改 `docker/observability/prometheus.yml` 的 `patroni`、`pg_backup`、`etcd`（port 2381）targets，以及 `docker-compose.observability.yml` 三個 exporter 的 `DATA_SOURCE_URI`。

以一台機器上的 3 組節點模擬，整台主機（主庫 + etcd）停止後 19–26 秒恢復寫入（3 次）；**沒有在 3 台實體主機上測試**。

HAProxy 與 PgBouncer 各兩個，能容忍其中一條路徑故障，但都和 app 在同一台主機。多台 app 主機時**每台各跑一組**（不要跨主機共用），
主機故障就由負載平衡器把流量導到其他 app 主機；目前 compose 的 nginx 與 app 主機仍是單點。

自動切換不能取代備份：誤刪的資料會立刻同步到所有副本，見下一節。

### PostgreSQL 備份與還原

以 pgBackRest 持續備份，可以還原到最近 14 天內的**任一時間點**：

- **WAL 連續歸檔**：每段寫滿就送到備份庫，沒寫滿最多等 60 秒。主機全毀時最多遺失約 1 分鐘的資料。
- **每日備份**：台灣時間 03:00（`BACKUP_HOUR_UTC=19`）差異備份，每 7 天一次完整備份；主庫切換後立即補一次增量備份。
  由目前的主庫執行，不需要 cron；第一次啟動時立即做完整備份。
- **每 7 天自動還原演練**：`pg_restore_drill` 把最新的備份還原出來，檢查所有資料頁、索引與訂單金額，再刪除。失敗會告警。
- 備份以 AES-256 加密。

**上線前必做的兩件事**

1. ⚠️ **另外保存 `docker/secrets/backup_encryption_key`**（例如密碼管理器）。遺失就無法還原任何備份，也不要和備份放在一起。
2. ⚠️ **設定異地備份**。預設只存在本機的 `pg_backup_repo` volume，主機或磁碟故障時會和資料庫一起消失：

   ```bash
   cd docker
   printf '%s' '<access key>' > secrets/backup_s3_key && printf '%s' '<secret key>' > secrets/backup_s3_key_secret
   echo 'BACKUP_S3_BUCKET=<bucket>' >> .env && echo 'BACKUP_S3_REGION=ap-northeast-1' >> .env    # 非 AWS 另設 BACKUP_S3_ENDPOINT
   docker-compose up -d
   ```

   bucket 只給這組金鑰讀寫權限，並建議開啟 versioning，避免主機被入侵時備份一併被刪除。

**查看與手動備份**

```bash
docker-compose exec -u postgres postgres_master pgbackrest info                              # 備份清單與可還原範圍
docker-compose exec -u postgres postgres_master python3 /etc/patroni/backup.py run full      # 立即備份（在目前的主庫執行）
docker-compose exec -u postgres pg_restore_drill python3 /etc/patroni/restore.py drill       # 立即演練一次
```

#### 救回誤刪的資料

還原到誤刪之前的時間點，放在獨立的資料庫，正式環境不受影響：

```bash
docker-compose exec -u postgres pg_restore_drill python3 /etc/patroni/restore.py at '2026-12-23 14:30:00+08'
docker-compose exec pg_restore_drill psql -h /tmp -U postgres ecommerce                      # 查詢
docker-compose exec -T pg_restore_drill pg_dump -h /tmp -U postgres -a -t <table> ecommerce > rows.sql   # 匯出，挑出需要的列寫回正式環境
docker-compose exec -u postgres pg_restore_drill python3 /etc/patroni/restore.py stop        # 用完刪除
```

#### 災難復原（資料庫全部損毀）

⚠️ 會刪除現有的資料庫。只要還有一個節點能啟動，就不要用這個方法。

```bash
docker-compose stop app1 app2 order_expirer flash_sale_worker
docker-compose rm -sf postgres_master postgres_replica postgres_replica2 etcd1 etcd2 etcd3
docker volume rm <project>_{postgres_data,postgres_replica_data,postgres_replica2_data,etcd1_data,etcd2_data,etcd3_data}   # 不要刪 pg_backup_repo
RESTORE_TARGET=latest docker-compose up -d        # 或指定時間點
docker-compose exec postgres_master patronictl list        # 等到 1 個 Leader、2 個 streaming
docker-compose up -d                              # 拿掉 RESTORE_TARGET
```

- 換到新主機：先把 `docker/secrets/` 與 `.env` 放回去，備份從 S3 讀取，其餘步驟相同。
- 還原失敗時，刪除上述 volume 後再試。
- 秒殺名額在 Redis：還原後請結束進行中的秒殺並重新建立。

| 環境變數 | 預設 | 說明 |
|---|---|---|
| `BACKUP_HOUR_UTC` | `19` | 每日備份時間 |
| `BACKUP_FULL_INTERVAL_DAYS` | `7` | 完整備份間隔 |
| `BACKUP_RETENTION_DAYS` | `14` | 可還原的天數 |
| `RESTORE_DRILL_INTERVAL_DAYS` | `7` | 還原演練間隔（告警門檻為 8 天，調大時一併修改 `alerts.yml`） |

**監控**：dashboard「PostgreSQL backup」兩格；告警 `BackupTooOld`、`BackupMissing`、`BackupFailed`、`BackupRepoDown`、`WalArchiveStalled`、
`BackupPageErrors`、`BackupSchedulerDown`、`BackupDiskLow`、`RestoreDrillFailed`、`RestoreDrillTooOld`。

**限制**

- 只備份 PostgreSQL。`docker/secrets/`、`.env` 要自行保存；Redis（登出黑名單、限流、秒殺名額）不備份。
- S3 故障時，本機備份庫的 WAL 會延遲約 2 分鐘；S3 恢復後自動補齊。備份庫全部無法寫入且累積超過 5 GB 時會放棄這些 WAL，避免塞滿主庫磁碟。
- 從舊版升級的資料庫沒有啟用 data checksums，`BackupPageErrors` 對它沒有作用，毀損要靠每週的演練發現。

**升級**：`./generate_secrets.sh` → `docker-compose build` → `docker-compose up -d`（資料庫重啟約 10 秒）。要避免中斷，先逐一更新副本，`patronictl switchover` 後再更新舊主庫（實測寫入停頓 2.1 秒）。

### 副本的讀取分流

- **哪些讀取走副本**：只有商品列表 / 搜尋（`app/db_replica.py` 的 `replica_read`）。購物車、訂單、登入、商品詳情一律走主庫：
  剛寫入就讀的資料（read-your-writes）在副本上可能還沒有；商品詳情的快取在寫入後主動失效，若從落後的副本回填，舊資料會留在快取中。
- **自動降級**：每個 worker 每秒探測副本。副本不在串流、落後超過 `REPLICA_MAX_LAG_SECONDS`、探測失敗，或查詢在副本上失敗時，
  改查主庫（失敗的那次查詢當場改到主庫重跑），恢復後自動切回。
- **主庫中斷時**：列表、搜尋、商品詳情由副本回應，內容可能略舊；詳情帶 `X-Cache: STALE` 且不寫入快取。
- **監控**：`/health/ready` 的 `replica` 欄位（不影響 readiness）；指標 `db_replica_healthy`、`db_replica_lag_seconds`、`db_replica_reads_total{target}`、`db_unavailable_responses_total`；
  告警 `PostgresReplicaNotServing`、`ReplicationSlotInactive`、`ReplicationSlotWalRetainedHigh`。
- **副本長時間停機**：主庫最多保留 2 GB WAL（`max_slot_wal_keep_size`），超過後以 `patronictl reinit` 重建該副本。
- 未設定 `DATABASE_REPLICA_HOST`（例如本機開發）時不使用副本，所有讀取走主庫。

| 環境變數 | 預設 | 說明 |
|---|---|---|
| `DATABASE_REPLICA_HOST` / `_PORT` / `_NAME` | 未設定 / `5432` / `ecommerce` | 副本連線；compose 為 `pgbouncer,pgbouncer2` / `6432` / `ecommerce_replica`。帳號密碼未設定時沿用 `DATABASE_READ_*` |
| `REPLICA_MAX_LAG_SECONDS` | `5` | 落後超過此秒數改查主庫。列表另有 10 秒快取，使用者看到的列表最多舊兩者相加 |
| `REPLICA_CHECK_INTERVAL_SECONDS` | `1` | 探測間隔 |
| `REPLICA_QUERY_TIMEOUT_SECONDS` | `2` | 副本上建立連線 / 單一查詢的上限，超過即改查主庫 |

### 集中式 log（Loki）

所有容器的 stdout / stderr 由 Alloy 收集、送到 Loki（保留 7 天），app 不需要改程式：

```
各容器 → Docker json-file（每個容器最多 5 × 10 MB，自動輪替）→ Alloy（讀檔、解析）→ Loki → Grafana
```

- **查詢**：Grafana →「E-commerce Logs」dashboard，或 Explore 選 Loki。常用 LogQL：
  - 某個請求從 nginx 到 app 的所有 log：`{service=~".+"} |= "<X-Request-ID>"`
  - app 錯誤：`{service=~"app.*", level="ERROR"}`；PostgreSQL 錯誤（ERROR 與 DETAIL / STATEMENT 合併成一筆）：`{service=~"postgres_(master|replica|replica2)", level="ERROR"}`
  - 各服務錯誤量：`sum by (service) (count_over_time({service=~".+"} | detected_level="error" [5m]))`
- **Label**：`service`（compose 服務名）、`container`、`stream`、`level`（app / PostgreSQL）。`request_id` 這類每個請求都不同的值放在 structured metadata 或用 `|=` 搜尋，不能當 label（每個值會變成一條 stream，Loki 索引會爆掉）。
- **log 告警**（Loki ruler，`docker/observability/loki/rules/`，送到同一個 Alertmanager）：`AppErrorLogs`（app ERROR log 增加，但 5xx 告警未觸發時）、`PostgresErrorLogs`、`PostgresSlowQueries`。
- **log 管線監控**（Prometheus）：`LogPipelineDown`、`LogsDropped`、`LogIngestionStalled`、`LokiRuleEvaluationFailing`。
- **安全**：Alloy 只透過 `docker-socket-proxy` 讀取容器清單（拒絕所有寫入、exec），不直接掛 Docker socket；log 檔目錄以唯讀掛載。
- **效能**：4 核心單機、每秒約 3,000 行 nginx log 時，收集端約 0.07 顆 CPU，吞吐與不收集時無差異（報告 §7.22）。nginx 的 log 等級由 nginx 自己寫入（`level` 欄位），收集端不逐行解析。
- 限制：單機 Loki、檔案系統儲存；多台主機或長期保存請改用物件儲存（S3 / GCS）。Loki 停機時 Alloy 在記憶體重試約 10 分鐘，更久的部分會遺失（各容器的 json-file 仍有最近 50 MB）。

### 秒殺（flash sale）

熱門商品限量搶購時，一般結帳會讓所有交易排隊等同一個商品列鎖。秒殺改走另一條路，三段各自只做一件事：

```
POST /flash-sales/{id}/purchase ─→ Redis Lua（時間窗、每人一件、扣名額）─→ 202 + reservation_id
                                        │ XADD fs:stream
                                        ▼
                     flash_sale_worker（consumer group，每批最多 500 筆一筆交易）─→ 訂單（pending 待付款）
                                        │
                     order_expirer：活動結束 30 秒後、沒有處理中的搶購時，未賣出的名額還回商品庫存
```

- 實測 5,000 人同時搶 1,000 件：所有人 5 秒內得到結果、0 錯誤；一般結帳賣完要 16 秒且約 70% 請求 503（報告 §7.24）。
  售完後的請求由各 worker 本地快取直接回 410，每秒約 4,200 個、p99 32 ms。
- **不超賣、一人一單**：DB 是帳本（`sold <= quota` CHECK、唯一索引 `(flash_sale_id, buyer_id)`），Redis 只決定誰有資格進入建單。
- **worker 掛掉不掉單**：entry 在 commit 後才 ack，重啟後重新處理；以 `checkout.idempotency_key = fs-<reservation_id>` 去重。
  實測秒殺進行中 `kill -9` worker、4 秒後重啟：1,000 單全數建立、無重複。
- **開賣前預熱使用者快取**：開賣瞬間上千位買家同時第一次呼叫 API，使用者快取冷的話每人各查一次 DB，搶購延遲約翻倍（報告 §7.26）。
  買家可先 `POST /flash-sales/{id}/subscribe` 登記關注；開賣前 2 分鐘內（`FLASH_PREWARM_LEAD_SECONDS`），order_expirer 把登記的買家
  每 1,000 人一條 SELECT 載入快取 Redis（5,000 人約 0.4 秒）。實測開賣時 DB 查詢從約 4,500 筆降到 8–34 筆，搶購 p50 4.7 → 2.3 秒（報告 §7.27）。
  代價：預熱的快取保留到開賣後 5 分鐘（`FLASH_PREWARM_HOLD_SECONDS`），停用帳號不受影響，仍立即生效。
- API 見 `api_documentation.md`「秒殺」；建立活動需賣家（自己的商品）或管理員。
- Grafana dashboard「E-commerce Flash Sale」：搶購結果、秒殺 API 延遲 / 狀態碼、worker backlog / 批次耗時、開賣前預熱、結算，以及最近建單批次的 Tempo trace。
- 監控：`flash_sale_purchases_total{outcome}`、`flash_sale_orders_total{outcome}`、`flash_worker_backlog`、`flash_worker_batch_seconds`、
  `flash_sale_users_prewarmed_total`；告警 `FlashSaleWorkerDown`、`FlashSaleBacklog`、`FlashSaleOrdersFailing`、`FlashSaleNotSettled`、`FlashSalePrewarmFailing`。
- 需要 Redis ACL 的 `~fs:*` 與 stream 指令（`docker/redis/start-redis.sh` 已設定；升級時重啟 redis 容器）。
- nginx 的 `worker_connections` 調到 8192（`docker/nginx-main.conf`）：預設 1024 在數千個同時連線時直接拒絕連線。

| 環境變數 | 預設 | 說明 |
|---|---|---|
| `FLASH_WORKER_BATCH_SIZE` | `500` | 每批最多建立的訂單數（一筆交易） |
| `FLASH_FINALIZE_GRACE_SECONDS` | `30` | 活動結束後多久結算（歸還未賣出名額） |
| `FLASH_SOLD_OUT_CACHE_SECONDS` | `1.0` | 售完後各 worker 不問 Redis、直接回 410 的時間 |
| `FLASH_SALE_MAX_QUOTA` / `FLASH_SALE_MAX_DURATION_HOURS` | `100000` / `168` | 建立活動的上限 |

### 分散式追蹤（Tempo）

`docker-compose.observability.yml` 開啟 OpenTelemetry tracing：

```
app / flash_sale_worker / order_expirer ─OTLP gRPC→ Alloy（tail sampling）→ Tempo（保留 3 天）→ Grafana Explore
```

- **一個 trace 包含**：HTTP 請求（名稱是路由樣板）、其中每一條 SQL（SQL 樣板，不含參數）、每個 Redis 指令 / pipeline / Lua script（只記指令名，不記 key 與值）。
  秒殺 worker 每一批一個 trace，以 span link 連回每個搶購請求的 trace。
- **查詢**：回應 header `X-Trace-Id`（被取樣的請求才有）→ Grafana → Explore → Tempo 貼上；
  或 TraceQL，例如慢於 500 ms 的下單：`{name="POST /api/v1/orders/" && duration > 500ms}`。
- **log ↔ trace**：app 的 JSON log 帶 `trace_id`；Loki 的 log 詳情有「View trace」連結，Tempo 的 span 有「Logs for this span」。
- **取樣模式**：

  | 模式 | `TRACING_SAMPLE_RATIO` | `TRACE_TAIL_BASELINE_PERCENT` | 留下的 trace | 滿載吞吐量 |
  |---|---|---|---|---|
  | 容量優先（預設） | `0.1` | `100` | 隨機 10% | 約 -4% |
  | 排查 | `1.0` | `10` | 錯誤 / 慢於 500 ms / 秒殺批次全部，其餘 10% | 約 -20% |

  切換：`TRACING_SAMPLE_RATIO=1.0 TRACE_TAIL_BASELINE_PERCENT=10 docker-compose -f docker-compose.yml -f docker-compose.observability.yml up -d`。
- **開銷**：span 由本專案的輕量 instrumentation 建立（`app/observability/tracing.py`）；官方 FastAPI / SQLAlchemy / redis instrumentation
  在本專案取樣 10% 時仍降 20% 吞吐量，原因與實測見報告 §7.24。
- **故障隔離**：Alloy 或 Tempo 停機不影響請求（實測 Alloy 停機 20 秒：18,397 個請求全部 200、p99 2 ms），span 在背景丟棄。
  告警 `TracingBackendDown`、`TraceSpansDropped`。
- 只啟動主 compose（沒有 collector）時 tracing 關閉（`TRACING_ENABLED` 預設 `false`）。

### 登入（bcrypt）

| 環境變數 | 預設 | 說明 |
|---|---|---|
| `BCRYPT_ROUNDS` | `12` | bcrypt cost（10–15）。每 +1 運算時間加倍：10 ≈ 58 ms、11 ≈ 113 ms、12 ≈ 229 ms。調整後，既有帳號在下次登入成功時自動以新 cost 重新雜湊 |
| `TEMPORARY_PASSWORD_TTL_HOURS` | `24` | 管理員重設的臨時密碼有效時間（1–168 小時） |
| `PASSWORD_HASH_THREADS` | `2` | 每個 worker 同時進行的 bcrypt 數 |
| `PASSWORD_HASH_QUEUE_TIMEOUT` | `2.0` | 等待 bcrypt 名額超過此秒數回 `503` + `Retry-After`（告警 `LoginHashingSaturated`） |
| `PASSWORD_HASH_NICE` | `5` | bcrypt 執行緒的 nice。CPU 有空時登入吞吐不變；CPU 吃緊時讓給其他 API。越大其他 API 越快、登入越慢 |

- 帳號不存在時也會做一次同成本的 bcrypt，回應時間與「密碼錯誤」相同，無法用回應時間探測帳號是否存在。
- 需要更高的登入吞吐：`BCRYPT_ROUNDS=10` 實測 16 → 61 login/s，代價是外洩的雜湊被離線破解的成本降為 1/4（OWASP 建議下限為 10）。詳見效能報告 7.21。

### 管理員

註冊 API 只能選擇 `buyer` 或 `seller`。第一個管理員先註冊一般帳號，再於主機上指定：

```bash
docker-compose exec app1 python -m app.jobs.set_user_role <username> admin
```

之後由管理員以 API 停用帳號、調整角色（`api_documentation.md`「管理員」）。變更立即生效，並寫入 `admin_audit_logs`。

⚠️ **從舊版升級**：舊版的註冊 API 可以直接指定 `"role": "admin"`，任何人都能成為管理員。升級後請檢查並降級不認識的帳號：

```bash
docker-compose exec -u postgres postgres_master psql -d ecommerce -c "SELECT id, username, email, created_at FROM users WHERE role = 'ADMIN'"
docker-compose exec app1 python -m app.jobs.set_user_role <username> buyer
```

### 帳號被盜的處理

- **使用者還能登入**：修改密碼（`PUT /api/v1/auth/password`），其他裝置會立即全部登出。只想登出、不改密碼時用 `POST /api/v1/auth/logout-all`。
- **盜用者已改掉密碼，或使用者忘記密碼**：管理員以 `POST /api/v1/admin/users/{id}/reset-password` 重設，盜用者立即失去存取權。把回傳的臨時密碼交給使用者，由他設定新密碼。**交付前務必以其他方式確認對方是本人**，系統無法代為驗證。
- **管理員自己忘記密碼**：在主機上執行（API 不能重設管理員的密碼，否則一個管理員能冒用另一個管理員）：

  ```bash
  docker-compose exec app1 python -m app.jobs.reset_password <username>
  ```

⚠️ **從舊版升級**：migration 0011、0012 必須在新版 app 啟動**之前**執行，否則登入會失敗。既有的 token 不受影響。滾動更新期間，還在跑舊版的 app 不會檢查 token 版本，也會讓臨時密碼直接登入，全部更新完再使用這些功能。

### Redis 帳號（ACL）

沒有密碼的連線一律 `NOAUTH`。帳號由 `docker/redis/start-redis.sh` 在啟動時依 secrets 產生：

| 使用者 | 給誰用 | 權限 |
|---|---|---|
| `app` | API、order_expirer | 只開放程式用到的指令；狀態 Redis 只能存取 `bl:*`、`rl:*`，快取 Redis 只能存取 `user:*`、`product:*`、`plist:*`。不能執行 `CONFIG`、`FLUSHALL`、`KEYS`、`DEBUG`… |
| `exporter` | redis_exporter | 只能讀取狀態資訊（`INFO`、`CONFIG GET`…），不能讀寫任何 key |
| `replica` | 狀態 Redis 的副本 | 只能複寫（`PSYNC`、`REPLCONF`） |
| `sentinel` | Sentinel | 監控與切換主從，不能讀寫任何 key |
| `default` | 維運人員 | 全部權限，以 `redis_admin_password` 保護：`docker-compose exec redis sh -c 'REDISCLI_AUTH="$(cat /run/secrets/redis_admin_password)" redis-cli'`。不停用它是因為 Redis 重播 AOF 時以 `default` 的權限執行 `MULTI/EXEC` 區塊，停用會讓多寫入的 Lua script 資料在重啟後遺失 |

新增 Redis 操作（新指令或新的 key 前綴）時，要同步更新 `start-redis.sh` 的白名單；`tests/test_redis_acl.py` 會比對 app 實際送出的指令與白名單，漏開時測試失敗。
正式環境若仍有漏網之魚，Redis 會記錄 NOPERM，`RedisAclDenied` 告警觸發（`ACL LOG` 可看到被拒絕的指令與使用者）。

換密碼：刪除 `docker/secrets/` 中對應的檔案 → 重跑 `./generate_secrets.sh` → 重啟用到它的服務
（Redis 密碼：`redis`、`redis_cache` 與 app / exporter；狀態 Redis 的 3 個節點與 3 個 Sentinel 要一起重啟，期間服務中斷；PostgreSQL 密碼要先在 DB 內 `ALTER USER`）。

### 方式二：本地開發

1. 安裝依賴（含測試工具；只執行 app 時用 `requirements.txt`）：
```bash
pip install -r requirements-dev.txt
```

2. 確保 PostgreSQL 和 Redis 正在運行

3. 執行資料庫遷移：
```bash
alembic upgrade head
```

4. 啟動開發伺服器：
```bash
uvicorn app.main:app --reload
```

## 測試與 CI

```bash
SECRET_KEY=test JWT_SECRET_KEY=test DATABASE_WRITE_PASSWORD=test DATABASE_READ_PASSWORD=test python -m pytest -q
```

GitHub Actions（`.github/workflows/ci.yml`）在每次 push、PR 與每週一執行：

- 單元測試
- 掃描所有套件（含間接套件）的已知漏洞。每週一也會跑，因為程式沒變時仍可能有新公布的漏洞
- 以 `docker/Dockerfile` 建 image、確認沒有打包到密碼，並從空資料庫跑一次 migration 升級與降級

**升級套件**：直接使用的套件寫在 `requirements.in`（測試工具在 `requirements-dev.in`），`requirements*.txt` 是產生的鎖定檔，不要手動修改：

```bash
pip install uv
./update_requirements.sh             # 修改 .in 之後
./update_requirements.sh --upgrade   # 間接套件一併升到最新
```

## 測試帳號

部署後可以使用以下測試指令註冊使用者：

```bash
curl -X POST "http://localhost/api/v1/auth/register" \
  -H "Content-Type: application/json" \
  -d '{
    "email": "test@example.com",
    "username": "testuser",
    "password": "test123456",
    "role": "buyer"
  }'
```

## 更多文件

詳細的 API 文件請訪問 http://localhost/docs
