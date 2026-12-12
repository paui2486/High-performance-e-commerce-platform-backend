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

4. 訪問：
- API 文件: http://localhost/docs
- 健康檢查: http://localhost/health（liveness）、http://localhost/health/ready（readiness，檢查 DB 與 Redis）

5.（選用）啟動監控堆疊：Prometheus + Grafana + exporters
```bash
docker-compose -f docker-compose.yml -f docker-compose.observability.yml up -d
docker-compose exec postgres_master psql -U postgres -d ecommerce -c "CREATE EXTENSION IF NOT EXISTS pg_stat_statements"
```
- Grafana: http://localhost:3000（admin / `docker/secrets/grafana_admin_password`），內建「E-commerce Backend Overview」dashboard
  （密碼只在 Grafana 第一次初始化時套用；既有部署改密碼：`docker-compose exec grafana grafana cli admin reset-admin-password "$(cat secrets/grafana_admin_password)"`）
- Prometheus: http://localhost:9090（告警規則：`docker/observability/alerts.yml`）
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
| `REDIS_CACHE_HOST` | 同 `REDIS_HOST` | **快取 Redis**（使用者快取）。可設 `allkeys-lru`；docker compose 預設為 `redis_cache` |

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

### Redis 帳號（ACL）

沒有密碼的連線一律 `NOAUTH`。帳號由 `docker/redis/start-redis.sh` 在啟動時依 secrets 產生：

| 使用者 | 給誰用 | 權限 |
|---|---|---|
| `app` | API、order_expirer | 只開放程式用到的指令；狀態 Redis 只能存取 `bl:*`、`rl:*`，快取 Redis 只能存取 `user:*`、`product:*`、`plist:*`。不能執行 `CONFIG`、`FLUSHALL`、`KEYS`、`DEBUG`… |
| `exporter` | redis_exporter | 只能讀取狀態資訊（`INFO`、`CONFIG GET`…），不能讀寫任何 key |
| `default` | 維運人員 | 全部權限，以 `redis_admin_password` 保護：`docker-compose exec redis sh -c 'REDISCLI_AUTH="$(cat /run/secrets/redis_admin_password)" redis-cli'`。不停用它是因為 Redis 重播 AOF 時以 `default` 的權限執行 `MULTI/EXEC` 區塊，停用會讓多寫入的 Lua script 資料在重啟後遺失 |

新增 Redis 操作（新指令或新的 key 前綴）時，要同步更新 `start-redis.sh` 的白名單；`tests/test_redis_acl.py` 會比對 app 實際送出的指令與白名單，漏開時測試失敗。
正式環境若仍有漏網之魚，Redis 會記錄 NOPERM，`RedisAclDenied` 告警觸發（`ACL LOG` 可看到被拒絕的指令與使用者）。

換密碼：刪除 `docker/secrets/` 中對應的檔案 → 重跑 `./generate_secrets.sh` → 重啟用到它的服務
（Redis 密碼：`redis`、`redis_cache` 與 app / exporter；PostgreSQL 密碼要先在 DB 內 `ALTER USER`）。

### 方式二：本地開發

1. 安裝依賴：
```bash
pip install -r requirements.txt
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
