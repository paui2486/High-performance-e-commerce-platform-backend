# 🛒 高流量電商平台後端系統

## 快速開始

### 方式一：Docker Compose 部署（推薦）

1. 進入 docker 目錄並複製環境變數：
```bash
cd docker
cp .env.example .env
# 編輯 .env 填入你的密鑰（REDIS_PASSWORD 必填，可用 openssl rand -hex 32 產生）
```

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
- Grafana: http://localhost:3000（admin / `.env` 的 `GRAFANA_ADMIN_PASSWORD`），內建「E-commerce Backend Overview」dashboard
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
> redis-cli -a "$REDIS_PASSWORD" ping
> ```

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
