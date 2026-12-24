# 效能壓測報告：瓶頸分析與調整方案

> 測試日期：2026-12-11　|　版本：`main @ c128810`　|　工具：Locust 2.48（`FastHttpUser`，closed-loop、wait=0 飽和測試）

## 1. 專案架構速覽

```
Client ──► nginx (least_conn, limit_req 10r/s/IP)
              ├─► app1: uvicorn --workers 2 (FastAPI + SQLAlchemy async + asyncpg)
              └─► app2: uvicorn --workers 2
                          │
                          ├─► PostgreSQL 15（單機；read/write engine 實際是同一個）
                          └─► Redis 7（僅 token blacklist，且 router 未使用）
```

分層：`routers → services → repositories → models`。四個 domain：auth / products / cart / orders。

## 2. 測試環境

| 項目 | 規格 |
|---|---|
| 主機 | 雲端容器，4 vCPU / 16 GB RAM |
| 部署 | 專案原生 `docker/docker-compose.yml`（nginx + app×2 + PG15 + Redis） |
| 資料 | 100,000 筆商品、201 位使用者 |
| 注意 | Locust 與受測系統共用 4 核心，絕對數值偏保守；**相對差異與瓶頸型態才是重點** |

部署時發現的問題：
- `docker/Dockerfile` 的 `apt-get install gcc g++ curl` 非必要（所有依賴皆有 wheel），拉長 build 時間並在受限網路下直接失敗。
- **沒有任何 Alembic migration**（`migrations/versions/` 不存在），`alembic upgrade head` 不會建表；本次以 `Base.metadata.create_all` 建表。

## 3. 壓測結果

### 3.1 原始 `locustfile.py`（經正式 nginx，200 users）

| 指標 | 結果 |
|---|---|
| 整體失敗率 | **69.6%** |
| `/api/v1/products` 失敗率 | 98.9%（全為 nginx 503） |
| register / login 失敗率 | 86% / 93% |

→ 全部來自 nginx `limit_req rate=10r/s`（單一來源 IP）。此外原腳本打錯端點：`/cart/add`（實際為 `/cart/items`）、`/products` 未帶結尾 `/` 會多一次 307 redirect（已在本次修正）。

### 3.2 各 Endpoint 飽和測試（無限流 nginx → app×2，50 users，25 秒）

| Endpoint | RPS | p50 | p95 | p99 | 主要耗用 |
|---|---:|---:|---:|---:|---|
| `GET /health`（框架基準） | 7,833 | 5 ms | 8 ms | 10 ms | Locust 本身 |
| `GET /products/{id}` | 1,639 | 27 ms | 53 ms | 84 ms | app CPU ~117%×2 |
| `GET /products/`（list） | 1,343 | 35 ms | 59 ms | 83 ms | app CPU ~120%×2 |
| `GET /cart/`（需認證） | 1,195 | 40 ms | 59 ms | 75 ms | app CPU ~130%×2 |
| `GET /products/?skip=9萬+`（深分頁） | 444 | 110 ms | 230 ms | 280 ms | **PG CPU 250%** |
| `GET /products/?search=` | **76** | 650 ms | 1,000 ms | 1,100 ms | **PG CPU 365%** |
| `POST /auth/login` | **15** | 2,800 ms | 4,800 ms | **12,000 ms** | **app CPU 200%（滿載）** |

### 3.3 驗證實驗

| 實驗 | 結果 |
|---|---|
| A. `/health` 與 login 同時壓測 | `/health` 由 7,833 rps / p50 5 ms 崩至 **85 rps / p50 250 ms / max 1.1 s** |
| B. search 400 users | **99.3% 失敗**：先出現 `TooManyConnectionsError` (500)，接著 nginx 判定兩台 upstream 全掛 → 129,961 次 **502 `no live upstreams`** |
| C. 200 人同時搶購庫存 50 的商品 | 成立 **74 筆訂單、賣出 74 件（超賣 48%）**，庫存卻顯示 0；另有 45 次 add-to-cart 因 `too many clients` 回 500 |

### 3.4 移除 nginx `limit_req` 後重測（正式 nginx，port 80）

`docker/nginx.conf` 已移除 `limit_req_zone` / `limit_req`。

**(a) 原 `locustfile.py`，200 users / 60 s（與 3.1 同條件）**

| Endpoint | 有限流（3.1） | 移除限流 | 移除後的失敗原因 |
|---|---:|---:|---|
| 整體 | 69.6% | **16.8%** | — |
| register | 86.0% | 15.0%（avg 6.2 s） | 500 `too many clients` |
| login | 93.0% | 57.0%（p95 8.1 s） | 502 `no live upstreams` |
| products | 98.9% | 14.6% | 502 |
| `/health` | 0% | **14.7%** | 502（連不碰 DB 的端點也受波及） |

因果鏈：`on_start` 中 200 人同時註冊/登入 → bcrypt 阻塞 event loop（B1）→ 已拿到 DB 連線的 request 卡著不釋放 → 連線數衝破 100（B2）→ 500 / connection reset → nginx `max_fails=1` 把兩台 upstream 都踢掉 → 全站 502。**移除限流只是把瓶頸從 nginx 推回應用層。**

**(b) 逐 endpoint 飽和測試（50 users）**：與 3.2 數值一致（誤差 < 5%；list 因全表 UPDATE 留下 dead tuple 略降至 1,091 rps），證實 3.2 測得的就是應用本身的上限。

**(c) 已登入使用者混合流量的容量曲線**（list 10 : detail 8 : cart 4 : search 2 : add-to-cart 1，think time 0.5–1.5 s，各 40 s）

| Users | 總 RPS | 失敗率 | 成功 RPS | list p99 | app CPU | PG CPU |
|---:|---:|---:|---:|---:|---:|---:|
| 100 | 99 | 0% | 99 | 150 ms | 16% | 48% |
| 300 | 295 | 0.1% | 294 | 590 ms | 44% | 144% |
| 500 | 460 | **30.2%** | 321 | 860 ms | 46–61% | 166% |
| 800 | 738 | **74.4%** | **189** | 1,400 ms | 32–39% | 99% |

- **容量上限約 300 併發使用者 / ~320 成功 RPS**；超過後 goodput 不升反降（典型的 congestion collapse）。
- 失敗時 app CPU 仍未滿載 → 瓶頸不是運算能力，而是 **search 慢查詢佔住連線 → 連線池/`max_connections` 耗盡 → nginx upstream 被標記為 down** 的連鎖反應（B2 + B4）。
- 建議：正式環境**不要直接拿掉限流**，改為 Phase 1 #8 的分級限流（login 嚴、瀏覽寬，並以真實 client IP 計算），同時優先處理 B1/B2/B4。

### 3.5 歸因實驗：是 index、table 設計，還是設定？

一次只改一個變數，以混合流量（3.4c）驗證：

| 變更 | search 單次查詢 | search 飽和 RPS | 500 users 失敗率 / 成功 RPS | 800 users 失敗率 / 成功 RPS |
|---|---:|---:|---:|---:|
| 原始 | 104 ms | 76 | 30.2% / 321 | 74.4% / 189 |
| + `pg_trgm` GIN index（name、description） | **0.8 ms** | **1,183** | 7.0% / 458 | 66.7% / 254 |
| + 連線池 10+10（4 workers × 20 = 80 < 100） | — | — | **0% / 491** | **0% / 674** |

| 下單超賣測試（庫存 50，200 人搶購） | 成立訂單 |
|---|---:|
| 原始 | 74 |
| + `CHECK (stock_quantity >= 0)` | **78（仍超賣）** |

結論：
- **Index 缺失**是搜尋瓶頸的主因（B4），補上後 PG CPU 從 365% 降到 34%。
- 但 index 補完後仍在 800 users 崩潰，真正的容量天花板是**連線池設定**（B2），調整後 800 users 零失敗，此時瓶頸才回到 app CPU（健康的退化模式）。
- **Table 欄位設計大致合理**，不是效能主因；CHECK constraint 也擋不住超賣，因為 lost update 每次寫回的都是「過期值 − 1」，永遠不會是負數 → 必須修改**應用層的扣庫存寫法**（B3）。

## 4. 瓶頸分析（依嚴重度排序）

### 🔴 B1. bcrypt 同步運算阻塞 event loop
- **位置**：`app/utils/security.py:360-386`，於 `async def login/register` 中直接呼叫。
- **原因**：`bcrypt.checkpw` cost=12 實測 **240 ms/op**，且是同步 CPU 運算。在 async worker 裡執行，該 worker 的 event loop 被整段卡住，同一 worker 上**所有**其他請求（連不碰 DB 的 `/health`）都要排隊。
- **算式**：4 workers × (1000/240) ≈ **16.7 login/s 理論上限**，實測 15.2 rps，完全吻合。
- **影響**：登入尖峰（活動開賣、App 推播後）會拖垮整個 API，而不只是登入。

### 🔴 B2. DB 連線池總量 > PostgreSQL `max_connections`，並引發 nginx 連鎖失效
- **位置**：`app/config.py:177-178`（pool_size=10、max_overflow=20）、`docker/nginx.conf` upstream。
- **原因**：每個 uvicorn worker 一個 pool → 2 容器 × 2 workers × 30 = **120 條 > PG 預設 100**。只要有慢查詢（B4）佔住連線，就會撞到 `too many clients`。
- **放大效應**：nginx upstream 預設 `max_fails=1 fail_timeout=10s`，少量錯誤即把兩台 app 都踢出，局部錯誤變成 **全站 502**。
- 另外 `get_db` 在整個 request 期間持有連線（含 auth 查 user、序列化），連線持有時間偏長。

### 🔴 B3. 下單流程 race condition → 超賣（正確性問題，非僅效能）
- **位置**：`app/services/order.py:985-1042`、`app/repositories/product.py:782-794`。
- **原因**：
  1. 讀庫存與寫庫存之間沒有鎖（無 `SELECT ... FOR UPDATE`、無條件式 UPDATE），ORM 以「讀到的值 − n」寫回 → **lost update**。
  2. `update_stock` 不足時回傳 `None`，但呼叫端**沒檢查**，訂單照樣成立。
  3. 預設 READ COMMITTED isolation 下，併發交易都看到同一份庫存。

### 🟠 B4. 商品搜尋為全表掃描
- **位置**：`app/repositories/product.py:770-776`，`ILIKE '%keyword%'` 同時套用 `name` 與 `description`。
- **原因**：前置萬用字元無法使用 B-tree index，EXPLAIN 顯示 **Seq Scan 過濾 99,950 列、單次 104 ms**。PG CPU 被吃到 365%，且長時間佔用連線 → 觸發 B2。

### 🟠 B5. OFFSET 深分頁 & 無 ORDER BY
- `skip=95000` 需掃描 95,020 列後丟棄（15 ms/次，資料越多線性惡化），RPS 由 1,343 降至 444。
- 列表查詢**沒有 ORDER BY**，分頁結果不穩定（可能重複/漏資料）。
- 沒有 `is_active` 相關索引。

### 🟡 B6. 缺少外鍵索引
- `orders.buyer_id`、`order_items.order_id`、`order_items.product_id`、`products.seller_id` 皆無索引；EXPLAIN 顯示「我的訂單」與 `selectinload(order_items)` 都是 Seq Scan，訂單量成長後會迅速惡化。
- 反之 `ix_*_id` 與 primary key 重複（`index=True` on PK），寫入時多維護一份無用索引。

### 🟡 B7. 每個認證請求都查一次 DB
- `get_current_user` 在 products / cart / orders 三個 router 各複製一份，每次請求都 `SELECT users`。
- Redis 幾乎未被使用：`auth_service.get_current_user` 的 blacklist 檢查沒被任何 router 用到，`/logout` 也沒呼叫 `revoke_token` → **登出無效**（安全問題）。

### 🟡 B8. 其他
- `DistributedRateLimiter` 從未註冊為 middleware；且以 `str(current_time)` 當 ZSET member，同一秒內的請求會被合併成一筆，計數錯誤。
- nginx 限流回 503（應為 429），且 `10r/s/IP` 對 NAT / 公司出口 / CDN 後方的使用者過嚴。
- 商品列表/詳情完全沒有快取，熱門讀取 100% 打到 DB 與 ORM。
- `--workers 2` 寫死，未依 CPU 核心數調整；全域 exception handler 使用 `print` + traceback，高錯誤率時本身成為 I/O 負擔。

## 5. 調整方案

### Phase 1：止血（1–3 天，低風險高報酬）

| # | 動作 | 對應 | 預期效益 |
|---|---|---|---|
| 1 | bcrypt 移出 event loop：`await anyio.to_thread.run_sync(bcrypt.checkpw, ...)`（或 `run_in_threadpool`） | B1 | `/health` 等其他請求不再被拖累；login 吞吐受 CPU 核數限制但不再造成全站延遲 |
| 2 | 改用 **Argon2id**（`argon2-cffi`）或維持 bcrypt cost 12 但加上登入專用限流 | B1 | 安全性不降、可調參數更彈性 |
| 3 | 連線池重新配額：`pool_size=5, max_overflow=5`（4 workers × 10 = 40），並加 `pool_timeout=5` 快速失敗 | B2 | 不再撞 `max_connections` |
| 4 | nginx upstream：`server app1:8000 max_fails=5 fail_timeout=5s;`，`proxy_next_upstream error timeout http_502;`，並加 `keepalive 64` | B2 | 局部錯誤不再放大成全站 502；減少 TCP 建連成本 |
| 5 | 庫存扣減改為**原子條件式 UPDATE** 並檢查結果：<br>`UPDATE products SET stock_quantity = stock_quantity - :q WHERE id=:id AND stock_quantity >= :q RETURNING id`<br>rowcount=0 → 整筆交易 rollback 並回 409 | B3 | 根除超賣 |
| 6 | 建立 Alembic 初始 migration，並補索引：`orders(buyer_id, created_at DESC)`、`order_items(order_id)`、`order_items(product_id)`、`products(seller_id)`、部分索引 `products(id) WHERE is_active`；移除重複的 `ix_*_id` | B5, B6 | 訂單查詢由 Seq Scan → Index Scan |
| 7 | 商品列表加 `ORDER BY id` | B5 | 分頁結果穩定 |
| 8 | nginx `limit_req_status 429;` 並依 endpoint 分級（login 嚴、商品瀏覽寬） | B8 | 正確語意 + 合理限流 |

範例（#5）：

```python
# app/repositories/product.py
from sqlalchemy import update

async def decrease_stock(self, db, product_id: int, qty: int) -> bool:
    stmt = (
        update(Product)
        .where(Product.id == product_id, Product.stock_quantity >= qty)
        .values(stock_quantity=Product.stock_quantity - qty)
        .returning(Product.id)
    )
    return (await db.execute(stmt)).scalar_one_or_none() is not None

# app/services/order.py — 依 product_id 排序扣減，避免 deadlock
for item in sorted(cart_items, key=lambda x: x.product_id):
    if not await product_repo.decrease_stock(db, item.product_id, item.quantity):
        raise HTTPException(409, f"Insufficient stock for product {item.product_id}")
```

範例（#1）：

```python
from fastapi.concurrency import run_in_threadpool

if not await run_in_threadpool(verify_password, password, user.hashed_password):
    raise HTTPException(401, "Incorrect username or password")
```

### Phase 2：架構優化（1–2 週）

| # | 動作 | 對應 |
|---|---|---|
| 1 | 搜尋改用 `pg_trgm` + GIN index（`gin (name gin_trgm_ops)`），或 PostgreSQL full-text search（`tsvector` + GIN）；中文搜尋需求大時評估 OpenSearch/Meilisearch | B4 |
| 2 | 分頁改 **keyset pagination**（`WHERE id > :last_id ORDER BY id LIMIT 20`），API 回傳 `next_cursor` | B5 |
| 3 | Redis cache-aside：商品詳情（TTL 60 s + 更新時 invalidate）、熱門列表頁；使用 `singleflight`/lock 防 cache stampede | B8 |
| 4 | 認證統一成單一 dependency（`app/dependencies/auth.py`），user 資料快取於 Redis 或直接信任 JWT claims（role、is_active），並修正 logout → blacklist | B7 |
| 5 | 引入 **PgBouncer**（transaction pooling）集中管理連線，app 端 pool 可縮小；同時可安全地水平擴充 app 容器 | B2 |
| 6 | 真正啟用讀寫分離（streaming replica），列表/詳情/搜尋走 read replica | B4, B5 |
| 7 | Gunicorn + `UvicornWorker`，workers = CPU 核數；壓測與服務分機執行 | 整體 |

### Phase 3：高流量場景（秒殺 / 大促）

- **庫存預扣放 Redis**：Lua script 原子 `DECR`，成功者進入 queue（Redis Stream / Kafka），由 worker 非同步落庫建單；DB 只承受平穩寫入。
- ~~下單 API 加 **Idempotency-Key**，避免使用者重送造成重複訂單~~ → 已完成，見 7.16。
- 觀測性：Prometheus + Grafana（`prometheus-fastapi-instrumentator`）、`pg_stat_statements`、OpenTelemetry tracing，取代 `print` 日誌；設定 p99 latency 與 error rate SLO。

## 6. Phase 1 修正後結果（2026-12-11 重測）

### 6.1 已實施的修正

| 項目 | 檔案 | 內容 |
|---|---|---|
| B1 bcrypt | `app/utils/security.py`、`app/routers/auth.py` | `verify_password_async` / `get_password_hash_async` 以 threadpool 執行；雜湊前先 `rollback()` 釋放 DB 連線 |
| B2 連線池 | `app/config.py`、`app/database.py` | `DB_POOL_SIZE=10`、`DB_MAX_OVERFLOW=10`（2×2×20=80 < 100）、`pool_timeout=5` |
| B2 nginx | `docker/nginx.conf` | `max_fails=5 fail_timeout=5s`、upstream `keepalive 64`、`proxy_next_upstream error timeout http_502` |
| B3 超賣 | `app/repositories/product.py`、`app/services/order.py` | 條件式 `UPDATE … WHERE stock_quantity >= :q RETURNING`，依 `product_id` 排序扣減，失敗回 409 並 rollback 整筆交易 |
| B4/B6 index | `app/models/*`、`migrations/versions/0001_initial_schema.py` | 首個 Alembic migration：pg_trgm GIN（name/description）、FK index、`orders(buyer_id, created_at)`、`CHECK (stock_quantity >= 0)`、移除重複的 `ix_*_id` |
| B5 排序 | `app/repositories/product.py` | 列表 `ORDER BY id`；搜尋 `ORDER BY id + 0`（見 6.3） |
| 新發現 | `app/database.py` | asyncpg 連線設定 `plan_cache_mode=force_custom_plan`（見 6.3） |
| 新發現 | `app/routers/auth.py`、`app/routers/orders.py` | register / 建立訂單 / 付款在回應前明確 `commit()`（見 6.3） |

### 6.2 前後對照

| 測試 | 修正前 | 修正後 |
|---|---:|---:|
| 原 `locustfile.py` 200 users 失敗率（無 nginx 限流） | 16.8% | **0%** |
| login 期間 `/health` RPS / p99 | 85 / 830 ms | **2,379 / 32 ms** |
| search 飽和 RPS / p99 | 76 / 1,100 ms | **1,035 / 110 ms** |
| 混合流量 300 users 失敗率 / 成功 RPS | 0.1% / 294 | 0% / 299 |
| 混合流量 500 users 失敗率 / 成功 RPS | 30.2% / 321 | **0% / 495** |
| 混合流量 800 users 失敗率 / 成功 RPS | 74.4% / 189 | **0% / 703** |
| 搶購（庫存 50，200 人，含多商品訂單） | 賣出 74（超賣） | **賣出 50，帳實相符，無 deadlock** |
| 註冊後立即登入（16 併發 × 320 次） | 偶發 401 | **0 失敗** |

尚未改善（屬 Phase 2 範圍）：
- **login 吞吐**仍受 bcrypt CPU 成本限制（約 14 rps / 4 workers）；差別在於不再拖垮其他 API。尖峰註冊時 login 平均延遲仍達 9.6 s → 需要水平擴充或登入專用限流。
- **深分頁** 444 → 270 rps：加上 `ORDER BY id` 後改走 PK index 掃描 9.5 萬列（為了分頁結果正確的代價），需改 keyset pagination。
- 混合流量 800 users 時 p99 約 1 s，瓶頸回到 app CPU（健康的退化模式）。

### 6.3 修正過程中的新發現

1. **asyncpg prepared statement 的 generic plan 陷阱**：asyncpg 一律使用 prepared statement，執行 5 次後 PostgreSQL 可能改用不看參數值的 generic plan，`ILIKE $1 … ORDER BY id LIMIT 20` 會沿 PK 逐列過濾（0.8 ms → 51 ms）。→ 連線層設定 `plan_cache_mode=force_custom_plan`。
2. **`ILIKE '%kw%'` 的筆數估計不可靠**：即使是 custom plan，planner 也會隨機對某些關鍵字高估命中數而選擇 PK 掃描（實測 abc4 55 ms；調高 statistics target 後換成 abc1 出問題）。→ 搜尋時以 `ORDER BY id + 0` 阻止 PK 掃描路徑，成本改為與命中數成正比（超泛用關鍵字在 10 萬筆時約 45 ms）。長期解法：全文檢索 / 搜尋引擎並以相關度排序。
3. **FastAPI 0.104 的 yield dependency 在回應送出後才 commit**：client 收到 200 時資料可能尚未持久化（註冊後立即登入偶發 401），若 commit 失敗則形成「回報成功但實際未寫入」。→ register / 下單 / 付款改為回應前明確 commit。其餘寫入端點（cart、products）仍有相同風險，建議 Phase 2 統一處理（例如改用 unit-of-work middleware 或升級 FastAPI 並調整 dependency 行為）。

### 6.4 既有資料庫升級注意

`0001` 是初始 migration，會建立所有資料表。若資料庫先前已用 `create_all` 建好表，`alembic upgrade head` 會因資料表已存在而失敗，請改為：

```sql
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE INDEX CONCURRENTLY ix_products_name_trgm ON products USING gin (name gin_trgm_ops);
CREATE INDEX CONCURRENTLY ix_products_description_trgm ON products USING gin (description gin_trgm_ops);
CREATE INDEX CONCURRENTLY ix_products_seller_id ON products (seller_id);
CREATE INDEX CONCURRENTLY ix_orders_buyer_id_created_at ON orders (buyer_id, created_at);
CREATE INDEX CONCURRENTLY ix_order_items_order_id ON order_items (order_id);
CREATE INDEX CONCURRENTLY ix_order_items_product_id ON order_items (product_id);
CREATE INDEX CONCURRENTLY ix_cart_items_product_id ON cart_items (product_id);
ALTER TABLE products ADD CONSTRAINT ck_products_stock_non_negative CHECK (stock_quantity >= 0);
DROP INDEX IF EXISTS ix_users_id, ix_products_id, ix_orders_id, ix_order_items_id, ix_cart_items_id;
```

接著執行 `alembic stamp 0001`。

## 7. Phase 2（第一批：commit 時序、認證統一、DB 來回次數）修正後結果

### 7.1 已實施的修正

| 項目 | 檔案 | 內容 |
|---|---|---|
| commit 時序 | `app/routing.py`、`app/database.py`、所有 router | 新增 `CommitBeforeResponseRoute`：endpoint 回傳後、回應送出**前**統一 commit；例外或狀態碼 ≥ 400 不 commit；commit 失敗回 500。`get_db` 收尾只做 rollback。涵蓋全部 11 個寫入端點（含先前遺漏的 cart、products、`PUT /orders/{id}`），並以測試強制所有 `/api` 路由使用此 route class |
| 認證統一 | `app/dependencies/auth.py`（新）、刪除 `app/services/auth.py` | 4 份 `get_current_user` 合併為 1 份；使用者資料快取 Redis（`user:{id}`，60 s），快取未命中才短暫取用 DB 連線 |
| 登出 | `app/routers/auth.py`、`app/utils/security.py` | access token 加 `jti`；`/logout` 把 access token（及選填的 refresh token）列入 Redis 黑名單，TTL = token 剩餘壽命 |
| refresh 輪替 | `app/routers/auth.py` | `/refresh` 檢查黑名單，換發後舊 refresh token 立即失效 |
| Redis 故障策略 | `app/dependencies/auth.py` | 黑名單查詢失敗 fail-closed（503）；使用者快取失敗退回 DB |
| DB 來回次數 | `app/database.py`、`app/config.py` | 唯讀 session 改用 AUTOCOMMIT engine（與寫入共用連線池）；`DB_POOL_PRE_PING` 預設關閉 |

### 7.2 序列化 CPU：量測推翻了原本的假設

原計畫是換 `ORJSONResponse`、讀取路徑改用 Core。實際拆解商品列表請求（20 筆）：

| 階段 | 耗時 |
|---|---:|
| DB 查詢 + 建立 ORM 物件 | 0.557 ms |
| DB 查詢 + Core dict | 0.533 ms |
| Pydantic 驗證（from ORM） | 0.070 ms |
| Pydantic → JSON-able | 0.017 ms |
| `json.dumps` | 0.033 ms |

ORM / Pydantic / JSON 合計不到 0.15 ms，換掉它們幾乎沒有效益，因此**沒有實施**。真正的成本在 DB 來回：追蹤 asyncpg 呼叫發現，一個唯讀請求要與 DB 來回 6 次：

```
BEGIN; → ; → ROLLBACK;      ← pool_pre_ping（每次取連線都探測）
BEGIN ISOLATION LEVEL ...;  ← 唯讀請求也開交易
SELECT ...                  ← 真正需要的
COMMIT;
```

修正後只剩 1 次 `SELECT`。

**關閉 pre-ping 的風險驗證**：100 users 持續流量下重啟 PostgreSQL，45 個失敗全部集中在重啟的那 1 秒，其中 41 個是 DB 根本無法連線（開著 pre-ping 也會失敗），因連線失效而多出的失敗只有 4 個，之後立即恢復。

### 7.3 前後對照（與 Phase 1 修正後相比）

| Endpoint（50 users 飽和） | Phase 1 後 | Phase 2 後 | 變化 | PG CPU |
|---|---:|---:|---:|---|
| 商品列表 | 1,081 | **1,422** | +32% | 59% → 40% |
| 商品詳情 | 1,336 | **1,602** | +20% | 62% → 43% |
| 搜尋 | 1,035 | **1,265** | +22% | 89% → 75% |
| 購物車 | 1,124 | 1,212 | +8% | 52% → 32% |
| 深分頁 | 270 | 328 | +21% | — |

| 混合流量 | Phase 1 後 | Phase 2 後 |
|---|---|---|
| 500 users | 0%，495 rps，list p95 11 ms | 0%，500 rps，list p95 **7 ms** |
| 800 users | 0%，703 rps，list p50 40 ms / p95 470 ms | 0%，793 rps，list p50 **4 ms** / p95 **11 ms** |
| 1,000 users | （未測） | 0%，980 rps，list p95 20 ms |
| 1,200 users | （未測） | 0%，945 rps，list p95 1,000 ms（app CPU 飽和，平順退化） |

容量上限由約 800 users 提升至約 **1,000 users**（受限於同機 4 vCPU，Locust 本身也佔用 CPU）。

### 7.4 功能驗證

| 驗證 | 結果 |
|---|---|
| 登出後 access token 存取 `/me`、`/cart` | 401 ✅ |
| 登出時一併註銷的 refresh token | 401 ✅ |
| 已使用過的 refresh token 再次使用（輪替） | 401 ✅ |
| 註冊 → 立即登入（16 併發 × 320） | 320/320 ✅ |
| 加入購物車 → 立即查詢（32 併發 × 1,000） | 1,000/1,000 ✅ |
| 搶購（庫存 50，200 人，含多商品訂單） | 賣出 50，無超賣 ✅ |
| 原 `locustfile.py` 200 users | 0% 失敗 ✅ |
| 單元測試 | 26 passed（新增 route class 6 項、認證 10 項）✅ |

### 7.5 已知限制與後續

- 使用者被停用或變更角色後，最多 60 秒才生效（快取 TTL）；目前沒有修改使用者的 API，未來新增時需呼叫 `invalidate_user_cache()`。
- 購物車請求在認證時需要 2 次 Redis 來回（黑名單 + 使用者快取），可改用 pipeline 合併為 1 次。
- ~~`PUT /orders/{id}` 允許任何賣家修改任何訂單~~ → 已修正，見 7.6。
- 登入吞吐量仍受 bcrypt 限制（約 14 rps），尖峰註冊時 cart / list 的 p99 會被拉高到秒級（CPU 競爭）。

### 7.6 訂單權限漏洞修正

實際重現後發現範圍比預期大，共 5 項：

| # | 漏洞 | 修正前 | 修正後 |
|---|---|---|---|
| V1 | 任何賣家可修改任何訂單 | 200 | 404 |
| V2 | 賣家可直接設定 `payment_status`、狀態任意跳轉（未付款 → 已送達、已送達 → 取消） | 200 | 422 / 409 |
| V3 | 任何賣家可讀取任何訂單，含買家收件地址與備註（個資外洩） | 200 | 404 |
| V4 | 他人訂單回 403、不存在回 404，可用遞增 id 探測訂單 | 403 / 404 | 404 / 404 |
| V5 | 取消訂單不歸還庫存 | 庫存遺失 | 原子歸還；已付款者標記 refunded |

做法：
- 權限集中於 `app/services/order.py`：買家只看自己的訂單；賣家只看、只改含自己商品的訂單（跨賣家訂單需管理員處理）；管理員不受限。無權限一律回 404。
- 狀態機 `STAFF_TRANSITIONS`；`PUT` 只接受 `status`（`extra="forbid"`）。
- 狀態更新改為 compare-and-set（`UPDATE … WHERE status = :expected`），付款與取消同時發生時不會產生「已付款但庫存已歸還」。

驗證：攻擊腳本重跑 5 項皆被擋下；正常出貨流程 paid → processing → shipped → delivered 正常；150 組「買家付款 × 賣家取消」同時發生，64 筆付款後被取消（refunded）、86 筆先被取消（付款回 400），庫存 1,000 → 1,000 完全一致；單元測試 52 passed（新增 26 項）。

已知限制：一筆訂單可能跨多個賣家，但資料模型沒有「依賣家拆單」，因此跨賣家訂單只能由管理員處理；買家也還沒有自行取消訂單的 API。

### 7.7 分層限流（Phase 2 ①）

**設計**：兩層各司其職，不重複。

| 層 | 位置 | key | 規則 | 擋什麼 |
|---|---|---|---|---|
| 1 | nginx `limit_req` / `limit_conn` | 來源 IP | 一般 API 100 r/s（burst 200）、同時 100 連線；`/api/v1/auth/` 另加 5 r/s（burst 20） | 洪水、爬蟲；被擋下的請求不會進 app |
| 2 | app（Redis GCRA，`app/ratelimit.py`） | IP / 帳號 / 使用者 | 登入 20/min/IP（burst 10）；註冊 10/hr/IP（burst 5）；refresh 30/min/IP；下單 10/min/使用者（burst 5）；付款 20/min/使用者 | 業務語意的濫用：暴力破解、假帳號、惡意下單囤庫存 |
| 2 | app（登入失敗計數） | 帳號（雜湊、不分大小寫） | 15 分鐘內失敗 5 次 → 暫停登入到視窗結束；成功登入清零 | 分散式暴力破解 / credential stuffing；鎖定期間不做 bcrypt，順便省 CPU |

- nginx 門檻刻意放寬：電信 CGNAT、公司 NAT 會讓大量使用者共用同一個 IP。
- GCRA 演算法：每個 key 只存一個時間戳，1 次 `EVALSHA`，沒有固定視窗在邊界放行 2 倍流量的問題，時間取 Redis `TIME`。
- 429 回應一律帶 `Retry-After`。
- **Redis 故障時 fail-open**（放行並計入 `redis_errors_total`）；token 黑名單維持 fail-closed（503）。
- 壓測機或內部批次用 `docker/nginx-ratelimit-exempt.conf` 與 `RATE_LIMIT_EXEMPT_CIDRS` 豁免，預設不豁免任何來源。
- 原本的 `app/utils/rate_limit.py` 從未掛上，而且同一秒內的請求在 sorted set 中互相覆蓋（member 都是同一個秒數），幾乎不計數。已刪除。

**修正過程中發現的兩個問題**

1. **client 可偽造來源 IP**。
   - uvicorn 設 `--forwarded-allow-ips "*"` 時，取 `X-Forwarded-For` **最左邊**的值當 client IP。
   - 但 nginx 用 `$proxy_add_x_forwarded_for` 把真實 IP **附加**在 client 自帶的值後面。
   - 結果是 client 送 `X-Forwarded-For: 6.6.6.6`，app 就把 6.6.6.6 當成來源 IP，任何以 IP 為 key 的限流都能被繞過。
   - 改為 `proxy_set_header X-Forwarded-For $remote_addr`（覆寫）。實測偽造後 app 看到的仍是真實 IP。
2. **Redis client 沒有 socket timeout**。
   - Redis 卡住時（實測以 `docker pause` 模擬），請求會無限期等待，fail-open / fail-closed 都來不及發生。
   - 加上 0.5 秒 timeout 後：登入 1.8 秒仍成功，需要 token 的 API 0.5 秒回 503，商品列表不受影響（21 ms）。

**驗證**

| 情境 | 結果 |
|---|---|
| 偽造 `X-Forwarded-For: 6.6.6.6` | app 記錄的 client_ip = 真實 IP |
| 同帳號連續錯誤密碼 | 第 1–5 次 401，第 6 次起 429（`Retry-After: 899`）；鎖定中正確密碼也 429；改大小寫或加空白無法繞過；其他帳號不受影響 |
| 同 IP 40 個並發登入 | 10 個進到 bcrypt；nginx 擋 21 個、app 擋 9 個 |
| 同使用者連續下單 8 次 | 前 5 次正常處理，第 6 次起 429 |
| 單一 IP 以 50 users 灌商品列表（未豁免） | 每秒 6,268 個請求中 98% 由 nginx 回 429，`request_time=0.000`、未轉發 upstream |
| Redis 停機 | 登入成功（fail-open）、需要 token 的 API 503（fail-closed）、商品列表正常；恢復後自動回復 |

### 7.8 觀測性（Phase 2 ⑧）

**內容**

- **Prometheus 指標**（`app/observability/`，`GET /metrics`，nginx 不對外轉發）：
  - HTTP：請求數、延遲 histogram、處理中請求數。`route` label 使用路由樣板，未匹配的請求一律為 `unmatched`，避免 label 數量爆炸。
  - DB：每個路由的 SQL 次數與耗時（SQLAlchemy cursor event 加 contextvars，不必改任何 repository）、連線池使用中的連線數、取不到連線的次數。
  - Redis 錯誤（依元件分類）、限流拒絕次數（依規則分類）、訂單狀態轉換次數。
  - 支援 uvicorn 多 worker：使用 `PROMETHEUS_MULTIPROC_DIR`，容器啟動時清空該目錄。
- **request id 全鏈路**：
  - nginx 產生 `$request_id` → 傳給 app → 回應 header `X-Request-ID` → 寫進 nginx 與 app 兩邊的 JSON log。
  - 未處理的例外改在 middleware 內處理，500 回應和錯誤堆疊都帶 request_id。原本是由外層的 `ServerErrorMiddleware` 處理，兩者都會遺失 request_id。
- **JSON 結構化 log**：
  - 慢請求（> `SLOW_REQUEST_MS`，預設 500 ms）以 WARNING 記錄，5xx 以 ERROR 記錄，都包含 route、status、耗時、SQL 次數與耗時、user_id、client_ip。
  - 每個請求的 access log 預設關閉，原因見下方效能量測。
- **nginx**：JSON access log 新增 `request_time`、`upstream_response_time`、`upstream_addr`、`limit_req` 欄位；`stub_status` 監聽 8080 port，只允許內網存取。
- **PostgreSQL**：啟用 `pg_stat_statements`，`log_min_duration_statement=200ms`。
- **健康檢查拆分**：
  - `/health`（liveness）不檢查外部相依，避免 DB 抖動時被 orchestrator 誤殺重啟。
  - `/health/ready`（readiness）檢查 DB 與 Redis，任一失敗回 503。
- **連線池耗盡回 503 加 `Retry-After`**，原本是 500。
- **觀測性堆疊** `docker/docker-compose.observability.yml`：
  - Prometheus、Grafana（自動建立 18 個面板的 dashboard）、postgres / redis / nginx exporter。
  - 10 條告警規則：instance down、5xx > 1%、p95 > 500 ms、連線池 > 80%、連線池 timeout、Redis 錯誤、暴力破解、每請求 SQL > 10、PG 連線、Redis 記憶體。
- **fail fast**：原本每支 router 用 `try/except` 註冊，import 失敗只印一行，就在缺少整組 API 的狀態下照常啟動。已改為直接啟動失敗。
- 登入的未預期錯誤不再把例外訊息（`detail=str(e)`）回給 client。

![Grafana dashboard](images/grafana-overview.png)

**效能開銷（同時段 A/B，單位 RPS）**

| 端點（50 users） | A 上一版 | B 新版（預設） | C 新版 + 每請求 access log |
|---|---|---|---|
| /health | 7,773 | 7,659（−1.5%） | 5,798（−24%） |
| 商品列表 | 1,336 | 1,357（+1.6%） | 1,205（−11%） |
| 商品詳情 | 1,645 | 1,574（−4.3%） | 1,466（−7%） |
| 購物車 | 1,318 | 1,211（−8.1%） | 1,144（−6%） |

混合負載 800 users、交錯跑兩回合：

| 回合 | 上一版 RPS | 新版 RPS |
|---|---|---|
| 1 | 788.9 | 783.1 |
| 2 | 781.4 | 769.7 |

- 吞吐量差距在 1–1.5% 內；兩個版本的 p99 本身就在 650–1,200 ms 之間波動。
- 主要開銷來自「每個請求一行 JSON log」（序列化加 stdout 寫入），而 nginx 已有含 request_id 的 access log，所以 app 的 access log 預設關閉（`ACCESS_LOG=false`）。

**觀測性立即找到的問題**

1. **`POST /cart/items` 每個請求跑 6 條 SQL**，p95 359 ms，是最慢的路由，列為下一步優化目標。
2. **所有路由花在 DB 的時間只占請求時間的 21–42%**：瓶頸在 app 的 CPU，跟 7.2 的分析一致。單純增加 DB 資源效果有限。
3. **商品 62963 每次讀取都回 500**：
   - 從 nginx log 的 request_id 一路追到 app 堆疊，原因是 DB 中價格為 0，而商品 schema 的「價格 > 0」驗證也套用在回應上。
   - 這筆是壓測種子資料造成的，但 DB 層沒有 `CHECK (price > 0)`，任何繞過 API 寫入的資料都可能讓商品永遠讀不出來。
4. **告警實測**：停掉 app2 → `AppInstanceDown` firing；讓 Redis 卡住後送出需要驗證的請求 → `RedisErrors{component="token_blacklist"}` firing。

### 7.9 已知限制與後續

- ~~🔴 Redis 使用 `allkeys-lru`，黑名單可被淘汰~~ → 已修正，見 7.10。
- ~~商品價格缺少 DB 層 `CHECK (price > 0)`~~ → 已修正，見 7.10。
- ~~待付款訂單會無限期佔住庫存~~ → 已修正，見 7.12。
- Redis 卡住時，登入要多等 1.5 秒（3 次呼叫各 0.5 秒 timeout）。可以加入 circuit breaker，連續失敗後短時間內直接跳過 Redis。
- 要送出告警通知需要另外部署 Alertmanager（目前只能在 Prometheus Alerts 頁面查看）。
- 正式環境應把容器 log 送到集中式系統（Loki / ELK）；容器重建後 `docker logs` 會消失。這次 A/B 測試時就遇到過。
- ~~`PUT /cart/items/{product_id}` 更新數量時不檢查庫存~~ → 已修正，見 7.15。
- ~~PostgreSQL / Redis 對外發布 port、Redis 無密碼~~ → 已修正，見 7.11。
- ~~Redis 目前只有單一密碼（`default` 使用者擁有全部權限）~~ → 已改為 ACL，見 7.18。
- ~~密碼以環境變數傳入容器，`docker inspect` 看得到~~ → 已改為 Docker secrets，見 7.18。

### 7.10 第二階段收尾：Redis 拆分、購物車寫入、價格約束

**A. 已登出的 token 會重新生效（Redis 淘汰策略）**

重現：登出後舊 token 回 401；把 Redis 塞滿，觸發淘汰 34,354 個 key 之後，黑名單全部消失，**同一個 token 回到 200**。

修正：
- 拆成兩台 Redis：
  - **狀態 Redis**（`redis`）：放黑名單和限流，設 `noeviction`，開 AOF。
  - **快取 Redis**（`redis_cache`）：放使用者快取，設 `allkeys-lru`，不持久化。
- 狀態 Redis 滿了會拒絕寫入，黑名單寫入失敗時，登出 / refresh 回 503，不再假裝成功。
- 告警新增 `StateRedisMemoryHigh`（> 80%）、`StateRedisEvictionPolicyWrong`、`CacheRedisEvictingHeavily`。
- `/health/ready` 同時檢查兩台 Redis。

驗證：

| 情境 | 結果 |
|---|---|
| 同樣塞滿狀態 Redis | 淘汰 0 個 key，黑名單仍在，已登出 token 仍是 401 |
| 狀態 Redis 滿時登出 | 503（token 仍可用，client 被明確告知登出失敗） |
| 狀態 Redis 滿時登入 | 200（限流 fail-open） |
| 快取 Redis 塞滿 | 正常淘汰 64 個 key，功能不受影響 |
| 誤把狀態 Redis 設成 `allkeys-lru` | 下一次 scrape 時告警表達式就觸發；改回後解除 |

修正過程中也修了兩個監控設定的錯誤：
- 原本告警用的 metric `redis_config_maxmemory_policy` 並不存在，正確的是 `redis_instance_info` 的 `maxmemory_policy` label。
- 自訂的 target label `role` 跟 exporter 原有的 `role`（master / replica）衝突，已改名為 `purpose`。

**B. `POST /cart/items`：6 條 SQL，而且並發時會遺失數量**

重現：同一使用者並發 20 次「加入 1 個」，全部回 200，**購物車只剩 4 個**。原因是「讀 → 在 Python 裡 +1 → 寫回」的 lost update。

修正：
- 改用一條原子 upsert：`INSERT … ON CONFLICT (user_id, product_id) DO UPDATE SET quantity = cart_items.quantity + EXCLUDED.quantity RETURNING …`，加上查商品共 **2 條 SQL**。
- 改用「累加後的數量」檢查庫存。原本只檢查這次加入的數量，可以分多次加到超過庫存。
- 下單時清空購物車原本是 SELECT 全部再逐筆 DELETE（N+1 條 SQL），改成一條 DELETE。

修正過程的測試又發現一個既有問題：
- **下單期間並發加入的其他商品會被一起刪掉**：既不在購物車，也不在訂單裡，實測 5/5 遺失。
- 原因是 `FOR UPDATE` 只鎖得住已經存在的列，並發 INSERT 的新列不受影響，而整批刪除又會把它一起刪掉。
- 改為下單時 `SELECT … FOR UPDATE OF cart_items` 鎖住要下單的列，並且只刪除這些列（`DELETE … WHERE id IN (…)`）。

驗證：

| 情境 | 修正前 | 修正後 |
|---|---|---|
| 並發 20 次加入同一商品 | 購物車剩 4 | 購物車 20（兩輪皆一致） |
| 每個加入購物車請求的 SQL 數（Prometheus 量測） | 6 | 2.00 |
| 庫存 5，每次加 2，加 4 次 | 4 次全部成功（購物車 8） | 200, 200, 400, 400（購物車 4） |
| 下單期間並發加入其他商品，30 輪 | 5/5 遺失 | 30/30 保留在購物車 |
| CartAdd 50 users（同時段交錯 A/B） | 551 / 548 RPS，p50 78 / 85 ms | 650 / 627 RPS（**+16%**），p50 65 / 70 ms |

**C. 價格約束**

- 商品 model 新增 `CHECK (price > 0)`；migration `0002`：
  - 先以 `NOT VALID` 加上約束：新寫入立即受檢查，不必掃描全表。
  - 既有資料全部合規時接著 `VALIDATE`；有違規資料時只輸出警告，不讓 migration 失敗，也不擅自修改資料。
- 「價格 > 0」的驗證從共用的 `ProductBase` 移到 `ProductCreate` / `ProductUpdate`：回應 schema 不再因為一筆舊資料讓讀取永遠回 500。
- 補上 `ProductUpdate` 原本完全沒有的價格與庫存驗證（之前可以把價格改成 0 或負數）。

驗證：

| 情境 | 結果 |
|---|---|
| 測試 DB 跑 migration | 1 筆違規 → `NOT VALID` 加警告；修正該筆後 `VALIDATE` 成功 |
| SQL 直接寫入 price=0 | 被 DB 拒絕 |
| 讀取價格 0 的舊商品 | 500 → 200 |
| API 建立 price=0 | 422 |
| API 更新 price 為 0、−10，或 stock 為 −1 | 422 |
| API 更新 price 為 120 | 200 |

**D. 壓測過程發現：upstream keepalive 競態**

- 混合負載 52,929 個請求中出現 1 個 502。nginx log 顯示是 `Connection reset by peer`。
- 原因：uvicorn 預設閒置 5 秒就關閉 keepalive 連線，nginx 卻會保留 60 秒並重用。GET 會靠 `proxy_next_upstream` 重試，**POST（下單、付款）不會重試，會直接 502**。
- 修正：uvicorn `--timeout-keep-alive 75`，nginx upstream `keepalive_timeout 60s`。
- 驗證：反覆「高並發 4 秒 → 閒置 8 秒」的重現腳本，connection reset 從 4 次降到 0 次。

**E. 壓測結果**（疊加 `docker-compose.loadtest.yml` 豁免限流）

逐端點（50 users，登入 20 users）：

| 端點 | RPS | p50 / p95 / p99（ms） | 失敗 |
|---|---|---|---|
| /health | 7,884 | 5 / 8 / 11 | 0 |
| 商品列表 | 1,415 | 30 / 61 / 140 | 0 |
| 商品詳情 | 1,684 | 23 / 62 / 140 | 0 |
| 搜尋 | 1,174 | 37 / 70 / 150 | 0 |
| 購物車 | 1,288 | 33 / 72 / 130 | 0 |
| 深分頁 | 322 | 140 / 320 / 390 | 0 |
| 登入 | 14.7 | 1,300 / 1,500 / 1,600 | 0 |

混合負載（keepalive 修正後）：

| users | RPS | p50 / p95 / p99（ms） | 失敗 | `/cart/items` p95 |
|---|---|---|---|---|
| 800 | 787 | 6 / 23 / 850 | 0 | 45 ms |
| 1,000 | 982 | 7 / 30 / 760 | 0 | 61 ms |

- 同一天修正前的 1,000 users 是 881 RPS、p95 710 ms。keepalive 連線反覆重建可能是原因之一，但 VM 本身也有波動，不把差距全部歸因於修正。
- 切回正式設定（不疊壓測檔）後再確認限流仍然有效：40 個並發登入中 30 個 429；400 個並發商品詳情中 138 個 429。

### 7.11 資料庫與 Redis 對外暴露、Redis 無密碼

**重現**（從主機對外 IP 連線，模擬外部攻擊者）：
- PostgreSQL 5432、Redis 6379 都可以直接連入。
- **Redis 不需要密碼**：`PING`、`CONFIG GET` 都能成功。

可能造成的危害：
- 清空登出紀錄，讓已登出的 token 全部復活。
- 改回會淘汰資料的設定（`allkeys-lru`）。
- 用 `CONFIG SET dir` 加 `dbfilename` 寫入任意檔案，進一步取得容器的執行權限。

**修正**
- 移除 PostgreSQL 與 Redis 的 `ports`，只留在 docker 內部網路。本機開發需要直連時疊加 `docker-compose.dev.yml`，只綁 `127.0.0.1`。
- 兩台 Redis 都設 `requirepass`。
  - `REDIS_PASSWORD` 是必填：未設定時 `docker compose` 拒絕啟動，錯誤訊息會指出缺少這個變數。（之後改為 ACL + Docker secrets，見 7.18）
  - 密碼寫進容器內權限 0600 的設定檔，不放在指令參數裡，`ps` 和 `docker inspect` 的 command 都看不到。
  - redis-server 以 `exec` 成為 PID 1，`docker stop` 時能正常寫完 AOF。
- app 和兩個 redis_exporter 都帶入密碼。

**驗證過程中發現並修正的兩個問題**

1. **只重建 app 容器就會整站 502**。
   - nginx 只在啟動時解析一次 `app1` / `app2` 的 IP，app 重建換了 IP 之後，nginx 一直連舊位址，直到手動重啟 nginx。
   - 修正：upstream 加 `zone` 和 `resolve`，設定 `resolver 127.0.0.11 valid=10s`，image 固定為支援此功能的 `nginx:1.31-alpine`。
   - 驗證：強迫 app1 換到新 IP（舊 IP 由其他容器佔住）。nginx 不重啟的情況下，約 10–20 秒內就開始 50/50 分流到新 IP，過渡期間 200 個請求全部成功。
2. **Redis 重啟後，已登入的請求會失敗**。
   - 連線池裡的舊連線已被 Redis 關閉，每條第一次使用時會 `ConnectionError`。黑名單查詢是 fail-closed，所以回 503。修正前 Redis 重啟後 10 個已登入請求中有 4 個 503。
   - 修正：只對 `ConnectionError` 重連重試一次。redis-py 的 `Retry` 預設也會對 `TimeoutError` 重試，所以必須明確限縮 `supported_errors`，否則 Redis 卡住時每個請求會多等 0.5 秒。
   - 驗證：Redis 重啟後 40 個已登入請求，連續 3 輪皆 40/40 成功；Redis 卡住時仍在 0.5 秒回 503，沒有重試。

**驗證結果**

| 項目 | 修正前 | 修正後 |
|---|---|---|
| 外部連 5432 / 6379 | 可連線 | 拒絕連線（對外只剩 80） |
| 未認證 `PING` / `CONFIG GET` | 成功 | `NOAUTH` |
| docker 網路內未認證或密碼錯誤 | 成功 | `NOAUTH` / `WRONGPASS` |
| 密碼出現在 command / `/proc/1/cmdline` | — | 否 |
| 重建 Redis 容器後黑名單 | — | 保留（AOF），已登出 token 仍被拒 |
| `.env` 未設 `REDIS_PASSWORD` | — | `docker compose` 拒絕啟動 |

壓測（疊加 `docker-compose.loadtest.yml`）：
- 逐端點與混合負載全部 0 失敗、0 個 429、0 次 connection reset。
- 800 users：789 RPS，p95 24 ms。
- nginx 新舊設定同時段交錯 A/B：health 7,119 / 7,421（舊）vs 7,139 / 7,505（新），差異在雜訊範圍內。同一設定兩回合之間本身就差 4–10%。

### 7.12 未付款訂單逾時取消

**問題**：下單即扣庫存，但待付款訂單永遠不會過期。
- 測試環境當時有 85 筆 PENDING 訂單，最久的已 243 分鐘，佔住 111 件庫存。
- 惡意或忘記付款的訂單會讓商品顯示缺貨（搶購時尤其嚴重）。下單限流只能降低速度，無法釋放已佔住的庫存。
- `orders` 也沒有能支援「找出逾時待付款訂單」的索引，隨訂單累積只能全表掃描。

**設計**

| 元件 | 做法 | 為什麼 |
|---|---|---|
| 獨立 job | `order_expirer` 服務（`app/jobs/expire_orders.py`），每 30 秒一輪 | 不放在 API worker 內：否則 2 容器 × 2 worker 各跑一份，API 擴容時 job 數量跟著變；job 與 API 的例外、連線互相隔離 |
| 認領訂單 | `UPDATE orders … WHERE id IN (SELECT … ORDER BY created_at LIMIT 200 FOR UPDATE SKIP LOCKED) AND status='PENDING' RETURNING id` | `SKIP LOCKED`：跳過正被付款（持有列鎖）或被其他 expirer 處理的訂單，多開 expirer 也不會重複歸還庫存 |
| 歸還庫存 | 依 `product_id` 彙總 → `ORDER BY id FOR UPDATE` 鎖商品 → 逐商品加回 | 與下單扣庫存相同的上鎖順序，避免 deadlock |
| 分批 | 每批 200 筆一筆交易，直到某批不足 200 | 交易短、鎖持有時間短，不擋下單與付款 |
| 付款期限 | `/pay` 的 CAS 加上 `created_at > now() - timeout` | 以 **DB 時鐘** 判斷，與 job 同一個時鐘；job 停擺時逾時訂單也不能付款 |
| 單輪上限 | `asyncio.wait_for(…, 60 s)` | DB 半斷線時 asyncpg 可能無限期等待；逾時放棄本輪，該批整筆 rollback、下一輪重新認領 |
| 部分索引 | `ix_orders_pending_created_at ON orders (created_at) WHERE status='PENDING'`（migration 0003，`CREATE INDEX CONCURRENTLY`） | 只收錄待付款訂單，大小與歷史訂單量無關；建索引不鎖表 |
| API | 回應新增 `payment_deadline`；逾時付款回 400 `Payment deadline has passed`；逾時取消後 `payment_status = failed` | 前端可顯示倒數，並區分「逾時」與「已付款／已取消」 |
| 觀測 | metrics：`orders_expired_total`、`order_expiry_runs_total{result}`、`order_expiry_last_success_timestamp_seconds`、`orders_pending_overdue`；dashboard 新增 Unpaid order expiry 面板 | — |
| 告警 | `OrderExpirerDown`（target 消失 5 分鐘）、`OrderExpirerStalled`（超過 5 分鐘沒有成功一輪）、`PendingOrdersOverdue`（逾時未處理 > 0 持續 10 分鐘） | 規則共 15 條 |

**驗證**

| 項目 | 結果 |
|---|---|
| 既有逾時訂單 | job 啟動第一輪 0.14 秒取消 85 筆（`cancelled / failed`）；3 個商品共 111 件庫存精確歸還，其餘 100,002 個商品庫存完全不變 |
| 部分索引（交易內灌 100 萬筆歷史訂單後 rollback） | 索引 16 kB（heap 89 MB）；掃描 **0.09 ms**（Index Scan）vs 強制 Seq Scan **78 ms**。目前 239 筆時 planner 選 Seq Scan，屬正確選擇 |
| 付款 vs 逾時取消競態 | 3 輪共 550 筆訂單，期限設在 0–3 秒內，期限前後 4 秒內隨機付款，**3 個 expirer 同時以 0.2 秒間隔掃描**：付款成功 221 筆 ⇔ 最終 `paid` 221 筆，不一致 0；非法狀態 0；庫存差異 0；3 個 expirer 處理筆數加總等於取消筆數（33 + 44 + 18 = 95），沒有重複處理 |
| 期限邊界 | 期限前 5 秒付款 → 200；期限後 1 秒付款（expirer 已停止）→ 400 `Payment deadline has passed`；expirer 恢復後第一輪即取消該筆 |
| DB 卡住（`docker pause` 15 秒，單輪上限設 5 秒） | 兩輪記錄 `expiry sweep timed out`，恢復後自動繼續成功，程序不中斷 |
| `docker stop` | 0.3 秒內收到 SIGTERM 正常結束（`order expirer stopped`） |
| 壓測（loadtest overlay，800 users 混合負載 60 秒，中途灌入 5,000 筆逾時訂單） | 794 RPS、p95 18 ms、0 失敗（前次 789 RPS / 24 ms）；5,000 筆在 0.3 秒內以 25 批取消，庫存精確歸還；expirer CPU ≈ 0% |
| 正式設定 | 回到正式設定後 40 次登入出現 429；Prometheus 7 個 target up、15 條規則健康 |

**注意**
- `ORDER_PAYMENT_TIMEOUT_MINUTES` 在 API 與 job 必須相同；compose 已讓兩者讀同一個變數。
- 驗證時發現 `POST /orders/` 每請求 11 條 SQL，會觸發 `SlowQueriesPerRequest`（門檻 10）→ 已優化為 5 條，見 7.13。
- 測試中在交易內插入 100 萬筆後 rollback，`orders.id` sequence 不會回捲（PostgreSQL 的 sequence 不受交易控制），之後的訂單 id 從 1,000,xxx 開始，不影響功能。

### 7.13 下單 SQL：10 + N 條 → 固定 5 條

**量測**：開啟 `log_statement=all` 追蹤一次 3 種商品的下單，共 13 條 SQL（10 + N，N = 商品種類數）。

| # | SQL | 來源 | 處理 |
|---|---|---|---|
| 1 | `SELECT cart_items … FOR UPDATE` | 讀購物車並上鎖 | 與 #10 合併為 `DELETE … RETURNING` |
| 2 | `SELECT products`（selectin） | 載入商品 | 改為依 id 順序 `FOR UPDATE` 鎖定並讀取 |
| 3…2+N | `UPDATE products` × N | 逐商品扣庫存 | 合併為一條 `UPDATE … FROM (VALUES …)` |
| +1 | `INSERT orders` | | 保留（RETURNING 取回 id 與 server default） |
| +1 | `SELECT orders` | `BaseRepository.create` 的 refresh | 移除 |
| +1 | `INSERT order_items` | | 保留（insertmanyvalues，一條） |
| +1 | `SELECT orders` | 第二次 refresh | 移除 |
| +1 | `DELETE cart_items` | 清購物車 | 併入 #1 |
| +3 | `SELECT orders` + `order_items` + `products` | 回應前重新載入整張訂單 | 移除：回應所需資料都已在記憶體中 |

（每條連線第一次遇到 enum 型別時，asyncpg 會另外送 3 條 typeinfo 查詢。這只發生一次，不算每請求成本。）

**新流程**（`OrderService.create_order_from_cart`）

1. `DELETE FROM cart_items WHERE user_id=… RETURNING product_id, quantity`
   - 一條 SQL 完成讀取、鎖定、清空購物車。
   - 下單失敗時交易 rollback，購物車原樣恢復。
   - 只刪除語句開始時已存在的列，下單期間並發加入的商品留在購物車。
2. `SELECT products WHERE id IN (…) ORDER BY id FOR UPDATE`
   - 依序上鎖（與逾時取消 job 同一順序），不會 deadlock。
   - 讀到的價格與庫存是鎖定後的權威值，檢查結果即為最終結果。原本的「先 fast-fail 檢查、再條件式 UPDATE」兩段式判斷因此合而為一。
3. `UPDATE products SET stock_quantity = stock_quantity - v.qty FROM (VALUES …) v WHERE … AND stock_quantity >= v.qty RETURNING id, stock_quantity`
   - 保留 `>=` 條件作為防超賣的最後一道檢查。回傳筆數不足時回 409 並 rollback。
   - 回傳的新庫存以 `set_committed_value` 寫回 ORM 物件，讓回應顯示扣減後的值。
4. `INSERT orders … RETURNING`
5. `INSERT order_items … RETURNING`
   - 明細以 `set_committed_value` 掛上已載入的商品。直接序列化回應，不需再查詢。

**驗證**

| 項目 | 舊版 | 新版 |
|---|---|---|
| 每請求 SQL（app metrics，3 種商品） | 13.00 | **5.00** |
| 下單壓測（50 帳號，每單加 3 種商品後下單，loadtest overlay，交錯 2 輪） | 101 / 99 orders/s，p95 330 / 310 ms | **120 / 117 orders/s**，p95 230 / 240 ms |
| 單一熱門商品搶購（100 帳號，20 秒） | 60 orders/s，p50 984 ms | **84–88 orders/s**，p50 610–619 ms |
| 搶購售完（150 帳號搶庫存 500） | — | 恰好售出 500、剩餘 0、0 超賣，其餘回 400 |
| 回應內容 | — | POST 回應與事後 `GET /orders/{id}` 逐欄位相同；商品庫存為扣減後的值 |
| 下單 × 並發加入其他商品（30 輪） | 30/30 留在購物車 | 30/30 留在購物車，0 遺失 |
| 下單失敗（缺貨 / 下架） | — | 400；購物車三筆完整保留；其他商品庫存未被扣 |
| Deadlock（80 帳號，兩個熱門商品一半正序、一半反序加入；3 個 expirer 以 0.2 秒並發歸還同兩個商品） | — | 395 筆全部 200、134 筆逾時取消；庫存精確；postgres 0 次 deadlock、expirer 0 錯誤 |
| 混合負載 800 users | 794 RPS | 788 RPS，0 失敗（不含下單，屬雜訊範圍） |

**為什麼搶購的提升比 SQL 數更明顯**：同一商品的下單會在該商品的 row lock 上排隊，吞吐上限約等於 1 ÷ 持鎖時間。
- 舊版從扣庫存（取得鎖）到 COMMIT 之間，還有 8 條 SQL 的來回。
- 新版從鎖定到 COMMIT 只剩 3 條。

**已知問題（既有，非本次引入）**：`GET /cart/` 會隱藏已下架商品，但下單會因為它回 400，使用者看不到也無法移除，結帳卡住 → 已修正，見 7.14。

### 7.14 購物車與結帳對「下架商品」的處理不一致

**重現**
1. 購物車放入商品 10、11、12，然後把 12 下架。
2. `GET /cart/` 只顯示 10、11，但 `POST /orders/` 回 400 `Product 'Product 12' is no longer available`。
3. 使用者看不到 12，也無法從畫面移除，每次結帳都失敗。

**修正原則**：購物車看到的內容，就是結帳會處理的內容。
- `GET /cart/` 列出全部項目，每項加上 `available` 與 `unavailable_reason`（`inactive` / `insufficient_stock`）；`total_amount` 只計入可結帳的項目。
- 結帳時略過下架商品，並把它留在購物車：`DELETE cart_items USING products … AND products.is_active` 只取出上架中的商品。SQL 數仍是 5 條；EXPLAIN 為 Nested Loop + `products_pkey` 查詢，27 筆購物車 0.47 ms。
- 庫存不足仍回 400，但購物車已標示是哪個商品，使用者可以調整數量。
- 只剩下架商品時回 400 `No available items in cart`，與 `Cart is empty` 區分（只在失敗路徑多查 1 條）。
- 取出購物車與鎖定商品之間剛好被下架（極罕見）：400 並 rollback，購物車恢復，之後會顯示為 `inactive`。
- 順手修正：`GET /cart/` 原本沒有 `ORDER BY`，列被更新或 rollback 後畫面順序會跳動。改為依加入順序（id）排列。

**驗證**

| 情境 | 結果 |
|---|---|
| 10、11、12（12 下架） | 購物車標示 12 為 `inactive`，`total_amount` 1,918.04；下單 200，訂單只含 10、11，金額 1,918.04，與購物車總額相同；12 的庫存未變，留在購物車且可移除 |
| 只剩下架商品 | 400 `No available items in cart`，購物車不變 |
| 庫存不足 | 購物車標示 `insufficient_stock`；下單 400，購物車不變；調整數量後下單 200 |
| 回歸 | 每單 5.00 條 SQL、117 orders/s；搶購庫存 500 恰好售完、0 超賣、0 deadlock；下單 × 並發加入 30/30 保留；`GET /cart/` 1,123 RPS（基準 1,140） |

### 7.15 `PUT /cart/items/{product_id}` 不檢查庫存

**問題**
- `PUT` 會直接把數量寫入資料庫，不檢查商品是否下架，也不檢查數量是否超過庫存。
- 例如庫存只有 10 件，也能把數量設成 999,999，要等到結帳才失敗。
- 同時繞過了「加入購物車」以累加後總量檢查庫存的規則。
- 實作是「SELECT 項目 → 修改 → flush → refresh 商品」，共 3 條 SQL。

**修正**（`CartService.update_quantity`，2 條 SQL）
1. 查詢商品。
2. `UPDATE cart_items SET quantity=… WHERE user_id=… AND product_id=… RETURNING *`。
3. 依序檢查：項目不存在 → 404；商品已下架 → 400 `Product is no longer available`；超過庫存 → 400 `Insufficient stock`。
   - 先 UPDATE 再檢查，讓「購物車沒有這個商品」優先回 404。
   - 4xx 不會 commit，`UPDATE` 會被 rollback。
4. 庫存檢查只是提早告知。購物車不保留庫存，結帳時仍會在鎖定商品後再檢查一次。

另外，`GET /cart/` 加上 `ORDER BY id` 依加入順序排列，已在 7.14 完成。本次補上 unit test，並以整合測試確認順序穩定。

**驗證**（商品 20 庫存 10）

| 操作 | 修正前 | 修正後 |
|---|---|---|
| 改為 5 / 10（= 庫存） | 200 | 200，DB 數量 5 / 10 |
| 改為 11 / 999,999 | **200，寫入 DB** | 400 `Insufficient stock`，DB 數量維持 10 |
| 改為 0 | 422 | 422 |
| 不在購物車 / 不存在的商品 | 404 | 404 |
| 商品已下架 | **200** | 400 `Product is no longer available` |
| 每請求 SQL | 3 | **2** |
| 加入購物車後庫存被調降 | 結帳 400，購物車沒有提示 | 購物車標示 `insufficient_stock`；PUT 降到 3 後標示消失，可正常下單 |
| `GET /cart/` 順序（加入順序 22、20、21，經 10 次更新後連讀 10 次） | 會跳動 | 全部為 22、20、21 |

**回歸**
- 全部 124 個 unit tests 通過。
- 下架商品情境、下單 × 並發加入（30/30）、搶購售完（500/500、0 超賣）、付款 × 逾時取消（3 個 expirer，200 筆一致、庫存差 0）、0 deadlock。
- 每次下單仍是 5 條 SQL，124 orders/s。
- 新舊 image 交錯 A/B 兩輪（loadtest overlay）：

| 測試 | 舊版（3db86c4） | 新版 |
|---|---|---|
| `/cart/` 50 users | 1,073 / 1,085 RPS | 1,127 / 1,090 RPS |
| 加入購物車 50 users | 597 / 569 RPS | 597 / 610 RPS |
| 混合 800 users | 787 / 789 RPS，p95 27 / 25 ms | 788 / 788 RPS，p95 30 / 23 ms |

  差異都在雜訊範圍內。Docker daemon 剛重啟後的第一次測量比平常低約 10%，新舊版都一樣，屬於冷啟動造成。

### 7.16 下單 Idempotency-Key、買家取消訂單

**問題**
1. **重複下單**：使用者連點兩次，或 client 逾時後自動重試，伺服器無法判斷是不是同一次結帳。目前第二次通常剛好因為購物車已空而回 400，但第一次成功的回應已遺失，使用者會以為下單失敗；若購物車在兩次之間有其他商品，就會變成兩張訂單。
2. **買家無法取消**：`PUT /orders/{id}` 只開放賣家與管理員。買家下錯單只能等 30 分鐘逾時，期間庫存一直被佔住。

**Idempotency-Key 設計**
- key 存在 `orders.idempotency_key`，並建立 `(buyer_id, idempotency_key)` 部分唯一索引（`WHERE idempotency_key IS NOT NULL`）。
- **為什麼不放 Redis**：key 和訂單在同一筆交易寫入，沒有「訂單已 commit、key 還沒記錄」的空窗（app 剛好在 commit 後當機也不會重複下單）。也不會再增加狀態 Redis（noeviction）的記憶體。
- 流程：
  1. 先以 key 查詢，找到就回傳既有訂單（依序重送）。
  2. 查不到才走原本的 5 條 SQL 下單。
  3. **並發重送**：後到者會卡在購物車列鎖上，先到者 commit 後，後到者取不到購物車項目（400），或寫入時撞到唯一索引。這兩種失敗都先 **rollback**（已扣的庫存、已刪的購物車全部恢復），再以 key 查一次：找到就回傳該訂單，否則照原本的錯誤回應。
- 同一個 key 搭配不同的地址或備註 → 422（依 IETF Idempotency-Key 草案）。
- 重送回應帶 `Idempotent-Replayed: true`；新增 metric `order_idempotent_replays_total{kind="sequential|concurrent"}`。
- migration 0004：新增 nullable 欄位只改 catalog；唯一索引以 `CONCURRENTLY` 建立，不阻擋下單。

**買家取消設計**
- 新增 `POST /orders/{id}/cancel`：`pending` → `cancelled`；`paid` → `cancelled` + `refunded`。`processing` 之後回 409，請買家聯絡賣家。
- 以 compare-and-set 更新狀態：與付款、逾時取消 job、賣家操作同時發生時只有一方成功，庫存只歸還一次。
- 新增 `increase_stock_bulk`：依 id 排序鎖定商品後，以一條 `UPDATE … FROM (VALUES …)` 歸還。上鎖順序與下單、逾時取消一致，避免 deadlock。

**驗證**

| 情境 | 結果 |
|---|---|
| 依序重送 3 次 | 同一筆訂單，DB 1 筆；後 2 次帶 `Idempotent-Replayed: true`；庫存只扣一次 |
| 同一個 key 同時送 20 次 × 10 輪 | 10/10 輪：200 次全部回 200、同一張訂單、DB 1 筆、庫存只扣一次；其中 93 次走「並發」路徑 |
| 撞唯一索引（另一筆交易持有同 key 未 commit 2 秒） | 等待 1.6 秒後回傳先到者的訂單；本次購物車的商品 31 庫存未被扣，購物車完整保留 |
| key 重用、內容不同 | 422 |
| key 格式錯誤（65 字元、含空白、空字串、中文） | 422 |
| 不帶 key | 行為不變（第二次 400 Cart is empty） |
| 取消待付款 / 已付款 | 200；`pending` / `refunded`；庫存精確歸還 |
| 再取消一次、processing / shipped / delivered | 409；庫存不變 |
| 取消別人的訂單、不存在的訂單 | 都是 404（無法探測）；別人訂單狀態不變 |
| 取消 vs 付款同時送出（3 輪 × 200 筆，順序隨機） | 只出現 3 種合法結果：先付款再取消（cancelled / refunded）、付款贏（paid，取消 409）、取消贏（cancelled，付款 400）；不合法組合 0；庫存差異 0 |
| 取消 vs 3 個 expirer 同時掃（3 輪 × 200 筆已逾期訂單） | 每筆恰好被取消一次（例：買家 118 + expirer 82）；庫存完整歸還；deadlock 0 |
| 下單吞吐（50 users × 30 秒，新舊版交錯 2 輪） | 舊版 136 / 130 orders/s；新版不帶 key 130 / 135；新版帶 key 136 / 138（雜訊範圍）。SQL：不帶 key 5 條、帶 key 6 條 |
| 搶購（150 帳號搶庫存 500） | 恰好售出 500，0 超賣 |
| 單元測試 | 147 passed（新增 23 項） |

**成本**
- 帶 key 的下單多 1 條走唯一索引的查詢 SQL。
- 索引大小：8,286 筆帶 key 的訂單約 584 kB；不帶 key 的訂單不進索引。
- 取消一筆訂單共 9 條 SQL：讀取訂單 3 + CAS 1 + 鎖商品 1 + 歸還 1 + 重新讀取回應 3。取消不是熱路徑，沒有再壓縮。

**部署注意**
- 先執行 `alembic upgrade head`，再更新 app。舊版 app 不讀寫新欄位，可以和新 schema 並存。
- key 永久保留在訂單上，不會過期；client 每次結帳都應產生新的 key。

### 7.17 購物車與結帳共用「可購買」判斷

**問題**：「這個商品能不能買」寫了 10 份，分散在 4 個檔案、兩種語言：

| 位置 | 寫法 |
|---|---|
| `GET /cart/` 標示 | Python：`not product.is_active`、`stock_quantity < quantity` |
| 加入購物車（3 處） | Python |
| 改數量（2 處） | Python |
| 結帳取出購物車 | SQL：`products.is_active IS true` |
| 結帳鎖定後檢查（2 處） | Python |
| 扣庫存 | SQL：`stock_quantity >= qty`（沒有檢查上架） |

7.14 的「購物車隱藏下架商品、結帳卻因它失敗」就是其中兩份不一致造成的。之後只要再加一個條件（例如賣家停權、限時販售），任何一處漏改，就會再出現一次。

**實測的不一致：NULL**（`products.stock_quantity`、`is_active` 原本 nullable）

| 商品狀態 | GET /cart/ | 加入 | 改數量 | 結帳 |
|---|---|---|---|---|
| `is_active = NULL` | **500** | 404 | 400 | 400 |
| `stock_quantity = NULL` | **500** | **500** | **500** | **500** |

- 同一個 NULL：Python 端 `None < 1` 拋 TypeError，SQL 端 `NULL >= 1` 則靜默為 false。
- 賣家以 `PUT /products/{id}` 送 `{"stock_quantity": null}` 時，NULL 會先寫入，回應驗證失敗後回 500。整筆剛好 rollback，所以沒有真的寫進去，但只是碰巧。
- 經由 SQL 或批次匯入寫入 NULL 時，所有把該商品放進購物車的買家都會卡住。

**修正**
1. **唯一定義**：`Product` 上的 SQLAlchemy hybrid，同一個函式本體在 Python 物件上回傳 bool，在類別上回傳 SQL 條件：
   ```python
   @hybrid_property
   def is_purchasable(self):            # 商品層級：結帳時略過、留在購物車
       return self.is_active == True    # SQL: products.is_active = true

   @hybrid_method
   def can_fulfill(self, quantity):     # 數量層級：結帳失敗，需調整數量
       return self.is_purchasable & (self.stock_quantity >= quantity)

   def unavailable_reason(self, quantity): ...   # "inactive" / "insufficient_stock" / None
   ```
2. **10 處全部改用它**，包含 SQL 的兩處：
   - 結帳取出購物車：`WHERE Product.is_purchasable`
   - 扣庫存：`WHERE Product.can_fulfill(v.qty)`。順帶補上「下架商品不可被扣庫存」這道防線。
3. **守門測試**：掃描 `app/services/*.py` 和 `app/repositories/cart.py`，直接讀 `is_active` 或比較 `stock_quantity` 就失敗。拿修正前的程式碼驗證，10 處全部被抓出。
4. **一致性測試**：同一個 hybrid 對「上架 × 庫存 × 數量」的所有組合，在 Python 與 SQL（SQLite）兩邊的結果必須完全相同。
5. **migration 0005**：`stock_quantity` 和 `is_active` 改為 NOT NULL，並加上 server default。
   - 回填：NULL 庫存 → 0；NULL 上架狀態 → false（原本兩邊都視為下架）。
   - 以 `CHECK … NOT VALID` → `VALIDATE` → `SET NOT NULL` 的方式執行，每步各自 commit，避免長時間鎖表。
6. **`ProductUpdate`**：`name`、`price`、`stock_quantity`、`is_active` 明確送 `null` 時回 422（原本 500）。

**之後要加可購買條件時**：只改 `Product.is_purchasable` 或 `can_fulfill`。條件需要 join 其他表（例如賣家停權）時，另寫 `.expression`（相關子查詢），並在一致性測試補上組合。

**驗證**

| 項目 | 結果 |
|---|---|
| 隨機一致性（200 輪：1–5 個商品，加入後隨機下架或調降庫存，比對 `GET /cart/` 推導的結果與實際結帳） | 0 輪不一致：可下單 108 輪的訂單內容與金額 = 畫面上可結帳的項目與總額，下架商品留在購物車；含庫存不足 74 輪全部 400 且購物車不變；只剩下架 18 輪全部 400 `No available items in cart` |
| migration 0005（事先放入 NULL 庫存與 NULL 上架狀態各一筆） | 回填為 0 / false；NOT NULL 與 default 生效；之後再寫 NULL 被 DB 拒絕；downgrade → upgrade 往返正常；約 10 萬筆商品共 1.4 秒 |
| 賣家送 null（4 個欄位） | 422（原本 500） |
| 回歸：下架商品 A/B/C 情境、PUT 數量、下單 × 並發加入 30/30、Idempotency / 取消全部項目、搶購 500 件 | 全部與修正前相同，0 超賣 |
| 單元測試 | 177 passed（新增 30 項） |

**效能**（新舊版交錯）

| 測試 | 舊版 | 新版 |
|---|---|---|
| `GET /cart/`（5 輪） | 1,224 / 1,216 / 1,127 / 1,143 / 1,176 | 1,157 / 1,184 / 1,126 / 1,132 / 1,085 |
| 加入購物車 | 662 / 635 | 650 / 659 |
| 混合 800 users | 790 / 789 | 791 / 790 |
| 下單（每單 5.00 條 SQL） | 133 / 135 | 126 / 134 |

- `GET /cart/` 的差異方向不固定（0%–8%），因此用 microbenchmark 直接量判斷本身的成本：hybrid 每個項目 0.96 µs，原本 inline 寫法 0.30 µs。
- 購物車平均 2 項，每個請求約多 1.3 µs，不到請求 CPU 時間的 0.5%，所以上表的差距屬於雜訊。
- 扣庫存的 WHERE 多了 `is_active = true`，仍是 PK 查詢，SQL 數不變。

### 7.18 Redis ACL、Docker secrets

**問題**
1. **Redis 只有一組密碼，而且擁有全部權限**：任何拿到 app 密碼的人（或 app 本身的漏洞，例如 SSRF、Redis 指令注入）都能執行 `FLUSHALL` 清空黑名單（已登出的 token 全部復活）、`CONFIG SET dir` 寫檔，或用 `KEYS *` 拖垮 Redis。exporter 也用同一組密碼。
2. **密碼以環境變數傳入**：`docker inspect`、`/proc/<pid>/environ`、錯誤回報附帶的環境資訊都看得到。實測 13 個容器的 `docker inspect` 中都能直接讀到 PostgreSQL、Redis 密碼與 JWT 金鑰。
3. **Grafana 實際的管理員密碼是 `admin`**：`.env` 沒有設定 `GRAFANA_ADMIN_PASSWORD`，用的是 compose 的預設值。

**Redis ACL**（`docker/redis/start-redis.sh`，啟動時依 secrets 產生 ACL 檔）

| 使用者 | 權限 |
|---|---|
| `default` | 管理員：全部權限，以 `redis_admin_password` 保護（維運用；app 不再使用） |
| `app`（狀態 Redis） | `~bl:* ~rl:*`；`GET SET EXISTS DEL INCRBY EXPIRE TTL TIME EVALSHA SCRIPT\|LOAD` + 連線指令 |
| `app`（快取 Redis） | `~user:*`；`GET SET DEL` + 連線指令 |
| `exporter` | 不能存取任何 key；`INFO CONFIG\|GET CLIENT\|LIST SLOWLOG LATENCY MEMORY\|STATS` |

- 白名單逐一列出指令，不用 category：category 會連帶開放日後新增的指令。
- ACL 檔只存密碼的 SHA-256，權限 0600，放在容器的 `/tmp`，每次啟動重新產生。
- **漏開權限的風險與防護**：
  - 部署後實測發現，redis-py 的 `incr()` 實際送出的是 `INCRBY`，而白名單只開了 `INCR`。結果登入失敗計數寫入失敗，**帳號鎖定悄悄失效**：限流是 fail-open，請求照樣成功，只在 log 留下 NOPERM。
  - 新增 `tests/test_redis_acl.py`：攔截 redis-py 實際送出的每條指令與 key，對照 `start-redis.sh` 的白名單與 key 前綴，Lua script 內的 `redis.call` 也一併檢查。把白名單改回 `INCR` 時，測試會指出缺少 `('state', 'incrby')`。
  - exporter 也漏了 `LATENCY HISTOGRAM`，看 exporter log 時發現並補上。
  - 新增告警 `RedisAclDenied`（Redis 伺服器端的 `NOPERM` 計數 > 0）。測試沒涵蓋到的漏網之魚，在正式環境也能即時發現。
- **為什麼不停用 `default`**：
  - 最初的設計是停用 `default`，另開 `admin` 使用者。部署後 Redis 的 errorstats 出現 6 萬筆 NOPERM，`ACL LOG` 顯示來源是 `fd=-1`、`user=default`、context 為 `multi` 的 client，也就是 Redis 啟動時**重播 AOF 的內部 client**。
  - 實測結果：
    - 單一寫入（一般指令、MULTI、Lua）在 AOF 中不會包成 `MULTI`，重播正常。
    - **寫兩個 key 的 Lua script** 會以 `MULTI/EXEC` 寫進 AOF。Redis 7.4 以 `default` 的權限檢查這段 `EXEC`，`default` 停用時重啟後兩個 key 都消失，資料無聲遺失。
  - 目前 app 的 GCRA script 只寫一個 key，所以不受影響；但日後任何多寫入的 script 都會中招。
  - 改為讓 `default` 當管理員帳號：沒有密碼的連線仍是 `NOAUTH`，app 與 exporter 的最小權限不變。修正後同一個測試，重啟後資料都在，NOPERM 為 0。
- **告警撞名**：`RedisErrors`（app 的 `redis_errors_total{component}`）和 redis_exporter 輸出的同名指標 `redis_errors_total{err}` 被加總在一起，上述 AOF 錯誤讓它一直誤報。已加上 `component!=""` 條件。

**Docker secrets**
- 7 個機密都改為 `docker/secrets/<名稱>` 檔案，由 `docker/generate_secrets.sh` 產生，並加入 `.gitignore`。容器內掛在 `/run/secrets/`；目錄權限 0700，檔案 0444，讓以非 root 執行的 app、Grafana、exporter 都能讀取。
- **app**：`app/config.py` 支援 `<名稱>_FILE`。
  - 只去掉檔尾換行。
  - 檔案不存在或是空檔時，啟動就失敗並指出是哪個設定。
  - 同時設定值與 `_FILE` 視為錯誤。
- **PostgreSQL**：`POSTGRES_PASSWORD_FILE`。
- **postgres_exporter**：`DATA_SOURCE_PASS_FILE`。
- **redis_exporter**：沒有 shell 的 scratch image，只接受 JSON 格式的密碼檔，因此由腳本另外產生 `redis_exporter_password_map`。
- **Grafana**：`GF_SECURITY_ADMIN_PASSWORD__FILE`。
- **從舊版升級**：`generate_secrets.sh` 會沿用 `.env` 中的 PostgreSQL 密碼與 JWT / SECRET 金鑰。資料庫不必改密碼，未過期的 token 也不會失效。Redis 的 ACL 密碼則一律重新產生。

**驗證**

| 項目 | 結果 |
|---|---|
| 13 個容器的 `docker inspect`（7 種機密逐一比對） | 都找不到任何機密；app PID 1 的環境變數裡只有 `*_FILE` 路徑 |
| 從舊 `.env` 升級 | PostgreSQL 密碼、JWT 金鑰、SECRET_KEY 與原值相同；部署前簽發的 token 用 secrets 讀到的金鑰驗證簽章通過；資料庫連線正常 |
| 未認證、`default` + 舊 requirepass 密碼、app + 錯誤密碼 | `NOAUTH` / `WRONGPASS` |
| AOF 重播（一般 SET、單寫入 / 多寫入 Lua、MULTI，寫入後重啟 Redis） | 全部保留；重播時 NOPERM 0 |
| app 執行危險指令（FLUSHALL、FLUSHDB、CONFIG GET/SET、KEYS、SCAN、DEBUG、SCRIPT FLUSH、EVAL、SHUTDOWN、MONITOR、CLIENT KILL、ACL LIST、INFO） | 全部 `NOPERM`（KEYS、DEBUG 以 `ACL DRYRUN` 確認） |
| app 存取前綴以外的 key（狀態 Redis 寫 `other:*`、`user:*`；快取 Redis 寫 `bl:*`） | `NOPERM` |
| exporter 讀寫 key、CONFIG SET | `NOPERM`；`INFO`、`CONFIG GET` 正常 |
| app 功能：使用者快取、登出黑名單、refresh 輪替、帳號鎖定（第 6 次 429）、成功登入清除計數、per-IP GCRA 限流 | 全部正常；`redis_errors_total` 未增加；log 中 0 筆 NOPERM / WRONGPASS |
| 監控 | 7 個 target 都是 up；`redis_up`、`pg_up` = 1；`maxmemory_policy` label（StateRedisEvictionPolicyWrong 告警依賴它）正常；16 條規則都健康（新增 `RedisAclDenied`）；app 送出 1 次無權限指令時 `RedisAclDenied` 觸發，`RedisErrors` 不再誤報 |
| Grafana | 重設為 secret 的密碼後 200，`admin` 401 |
| 負載（壓測設定） | `GET /cart/` 1,133 RPS；混合 800 users 790 RPS、p95 21 ms，與先前相同；ACL 下 0 筆權限錯誤 |
| 單元測試 | 187 passed（新增 10 項：ACL 白名單 4、`_FILE` 讀取 6） |

**維運注意**
- **新增 Redis 操作**：新指令或新的 key 前綴（例如商品快取）要同步更新 `start-redis.sh`，`tests/test_redis_acl.py` 會把關。
- **換密碼**：刪除對應的 secret 檔，重跑 `generate_secrets.sh`，再重啟用到它的服務。
  - PostgreSQL 要先在資料庫內 `ALTER USER`。
  - Grafana 用 `grafana cli admin reset-admin-password`。
  - 這兩者的密碼都只在第一次初始化時套用。
- **重啟 Redis 的瞬間**：限流的 pipeline 會有零星「Connection closed by server」（實測 2 次，fail-open，請求不受影響），`RedisErrors` 告警會短暫觸發後自行解除。
- **`RedisAclDenied` 觸發時**：用管理員帳號執行 `ACL LOG` 查看被拒絕的使用者、指令與 key，再決定要補白名單還是追查來源（白名單外的指令也可能是入侵跡象）。
- ~~**`docker/.env.backup.20251103_172124`** 是早期提交進 git 的檔案，內容是範例值，不是真實密碼，建議之後刪除。~~ → 已刪除，`.gitignore` 加入 `.env.backup*`。檔案仍在 git 歷史中；內容是範例值，不需要改寫歷史。

### 7.19 Keyset pagination、商品快取

**問題**
1. **OFFSET 深分頁打爆 DB**：`GET /products/?skip=90000` 要沿 PK 掃過並丟棄 9 萬列（`EXPLAIN`：Index Scan 90,020 列、16,037 buffers、28.7 ms）。50 users 打深頁只有 **234 RPS**，PostgreSQL CPU **318%**（4 核幾乎滿載），任何人都能用一個網址拖慢整個 DB。
2. **商品詳情 / 列表每次都查 DB + ORM + pydantic 序列化**：瓶頸是 app CPU（120%+ / 容器），不是 DB。

**Keyset pagination**（`app/repositories/product.py`、`app/routers/products.py`）
- 新增 `cursor` 參數：`WHERE id > :last_id ORDER BY id LIMIT n`，從 PK index 直接定位起點，成本與頁深無關（`EXPLAIN`：6 buffers、0.04 ms）。分類、搜尋都可搭配 cursor。
- 回應 body 仍是 `List[Product]`，舊 client 不受影響；下一頁放在標頭 `X-Next-Cursor` 與 RFC 8288 `Link: <…>; rel="next"`，沒有標頭就是最後一頁。
- cursor 是不透明字串（base64url 的 `id:<n>`），解析失敗回 `400`。日後排序鍵改成 `(created_at, id)` 時，client 不必修改。
- `skip` 標為 deprecated，**上限 10,000**（超過回 `422`），堵住深 OFFSET 拖垮 DB 的入口。`cursor` 與 `skip` 同時使用回 `400`。
- 其他輸入上限：`limit` 1–100、`category` / `search` ≤ 100 字元、`product_id` 1 ~ 2⁶³−1（超出 BIGINT 範圍直接 422，不送進 DB）。

**商品快取**（`app/services/product_cache.py`，快取 Redis，allkeys-lru）

| | 詳情 `product:{id}` | 列表 `plist:<hash>` |
|---|---|---|
| 存什麼 | 序列化好的 JSON bytes，命中時直接回傳（不跑 ORM、不跑 pydantic） | JSON bytes + 下一頁 cursor |
| TTL | 30 s ± 20% jitter（避免同時過期） | 10 s ± 20% |
| 失效 | **commit 後主動刪除**：賣家建立 / 修改 / 下架、下單扣庫存、買家 / 賣家取消、逾時取消歸還庫存 | 不主動失效（分頁組合太多），價格 / 庫存最多舊 10 s |
| 404 | 負快取 10 s，防止隨機 id 打穿到 DB；建立商品時會失效 | — |
| 搜尋 | — | 不快取（組合無限、命中率低） |

- **commit 後才失效**：寫入時以 `mark_products_changed` 記在 `AsyncSession.info`，`CommitBeforeResponseRoute` commit 成功後才 `DEL`（`order_expirer` 在每批 commit 後做同樣的事）。如果在 commit 前刪除，併發的讀取會在 commit 前用舊資料回填。rollback 時（例如 Idempotency-Key 併發重送）由 SQLAlchemy `after_rollback` 事件丟棄待失效清單；回 4xx 的請求不會 commit，也不會失效。
- **Stampede**：同一個 worker 內同一個 key 同時未命中時，只有一個請求查 DB，其他請求等待並共用結果（singleflight，例外也一起傳遞）。實測 100 個併發未命中只查 1 次 DB。
- **Redis 故障**：讀寫失敗一律降級為查 DB（`redis_errors_total{component="product_cache"}`）。失效失敗只記錄 `product_cache_invalidate`，不讓已 commit 的請求變成錯誤，最多舊一個 TTL。兩者都會觸發既有的 `RedisErrors` 告警。
- **正確性不依賴快取**：加入購物車與結帳一律以 DB 即時檢查（`Product.can_fulfill`，見 7.17）。快取只用在「瀏覽」，最壞情況是看到幾秒前的庫存數字。
- ACL：快取 Redis 的 `app` 加上 `~product:* ~plist:*`，指令不變（`GET SET DEL`）。`tests/test_redis_acl.py` 也涵蓋新路徑。
- 開關與 TTL：`PRODUCT_CACHE_ENABLED`、`PRODUCT_CACHE_TTL`、`PRODUCT_NEGATIVE_TTL`、`PRODUCT_LIST_CACHE_TTL`；指標 `product_cache_requests_total{kind, result}`；回應標頭 `X-Cache: HIT | MISS | BYPASS`。

**實作中發現的 bug（已修正，測試補強）**：快取 Redis 的 client 設了 `decode_responses=True`（使用者快取需要 str），讀回來的是 `str` 而不是 `bytes`。結果 **404 負快取命中時回 200、body 是 `-`**，列表快取命中則是 `TypeError` → 500。單元測試的 FakeRedis 回傳 bytes，所以沒抓到；第一輪壓測 list 出現 5 萬筆 500 才發現。修正方式是讀取後統一轉回 bytes，並讓 FakeRedis 比照真實 client 回傳 str；端對端腳本也補上「負快取命中時狀態碼仍是 404」與「命中 / 未命中回應逐位元組相同」的檢查。

**前後對照**（壓測設定、50 users、30 s、各 endpoint 單獨飽和；同一台機器、同一份資料）

| 場景 | 修改前 | 修改後 | DB CPU（前 → 後） |
|---|---|---|---|
| 深分頁（第 9 萬筆起） | OFFSET：**234 RPS**、p99 470 ms | cursor、不開快取：**1,331 RPS**（5.7×）<br>cursor + 快取：**2,220 RPS**、p99 90 ms | 318% → 46% / 22% |
| 中段分頁（第 9,000 筆起，OFFSET 仍可用） | 870 RPS、p99 310 ms | 3,181 RPS、p99 57 ms（列表快取） | 164% → 23% |
| 列表前 200 頁 | 1,290 RPS、p99 300 ms | **3,584 RPS**、p99 36 ms | 44% → 1% |
| 列表，10 users（非飽和） | — | 2,568 RPS、**p99 9 ms**（驗收目標 < 20 ms） | 1% |
| 詳情，熱門分布（80% 落在 1,000 個商品） | 1,565 RPS、p99 240 ms | **3,371 RPS**、p99 47 ms | 44% → 12% |
| 詳情，10 萬個 id 均勻隨機 | 1,595 RPS | 1,705 RPS（30 s 內命中率低，主要省在 404 與重複 id） | 44% → 37% |
| 無限捲動（從隨機頁深依 `X-Next-Cursor` 連翻 50 頁，幾乎都未命中） | （OFFSET 無對應） | 1,349 RPS、p99 160 ms | 41% |
| 搜尋（不快取，回歸檢查） | 1,158 RPS（7.18 時期） | 1,167 RPS | 不變 |

- 深分頁的 DB 成本從「與頁深成正比」變成固定；剩下的瓶頸回到 app CPU（每個容器 115–125%）。
- 混合負載（Browse，800 users）：784 RPS，app CPU 73%（之前 85–89%）；300 users 時各 endpoint p95 ≤ 13 ms。p99 的數百毫秒到 1 秒出現在 locust 同時啟動所有 user 的那一秒，與先前各輪相同。

**功能驗證**（實際堆疊，`cache_e2e.py` 22 項全部通過）

| 項目 | 結果 |
|---|---|
| 先查尚未建立的 id（404 被負快取）→ 建立商品 → 立即 GET | 200（負快取已失效） |
| 賣家改價、下架、重新上架 | 下一次 GET 立即反映（`X-Cache: MISS`） |
| 下單扣庫存、買家取消、`order_expirer` 逾時取消 | 詳情庫存立即正確（7 → 10、8 → 10） |
| 賣家改別人的商品（403） | 快取保留（失敗的請求不失效） |
| 以 cursor 翻完整張表（limit 100） | 1,001 頁、100,001 筆 = DB 上架商品，0 重複 0 遺漏，最慢一頁 53 ms |
| 分類 + cursor、搜尋 + cursor | 與 DB 結果完全一致 |
| 快取命中與未命中 | body、`X-Next-Cursor`、`Link` 逐位元組相同；`price` 仍是字串 `"12.50"`，中文不轉義 |
| 錯誤參數 | 壞 cursor 400、cursor + skip 400、`skip=90000` 422、`skip=10000` 200 |
| ACL | 快取 Redis 0 筆 NOPERM |
| 單元測試 | 225 passed（新增 38 項：cursor 編解碼、命中 / 負快取 / singleflight / 例外傳遞 / Redis 故障降級、commit 後失效與 rollback 丟棄、路由行為與序列化一致性） |

**已知限制**
- 快取失效只在同一個 Redis：日後快取改成多區域或多台時，需要改用 pub/sub 或版本號。
- cache-aside 仍有極小的回填競態：讀到舊資料的請求在 `DEL` 之後才寫回。這種情況由 TTL 兜底，最多舊 30 s。
- 改用 read replica 時要注意：commit 後立即失效、但 replica 尚未追上時，讀取會把舊資料回填。屆時改為延遲二次刪除，或讓失效後的第一次讀取走 primary。
- singleflight 只在 worker 內：4 個 worker 同時未命中，最多查 4 次 DB。
- 前端若以 `skip` 翻超過 10,000 筆會收到 422，需改用 cursor（API 文件已更新）。

### 7.20 Redis circuit breaker、PgBouncer

#### Redis circuit breaker

**問題**：Redis「卡住」（網路分割、主機過載、慢指令阻塞；連線還在但不回應）時，每條指令都要等滿 `REDIS_SOCKET_TIMEOUT` 0.5 秒才失敗：
- 登入要多等 1.5 秒（per-IP 限流、帳號失敗計數查詢、清除失敗計數，共 3 次）。
- 每個已登入請求的黑名單查詢要等 0.5 秒才回 503。
- 快取 Redis 卡住時，每個已登入請求的使用者快取讀寫、每次商品詳情查詢都要多等 0.5～1 秒。

請求在 app 內堆積，佔住 worker 與 DB 連線，一個 Redis 的故障被放大成整站變慢。

**做法**（`app/redis_breaker.py`）：
- 狀態 Redis 與快取 Redis 各有一個 breaker，每個 worker 各自計算。
- **CLOSED**：連續 `REDIS_BREAKER_FAILURE_THRESHOLD`（5）次連線層失敗（連不上、逾時）→ **OPEN**。
- **OPEN**：不碰 Redis，直接丟 `CircuitOpenError`。它是 redis-py `ConnectionError` 的子類別，既有的 `except RedisError` 分支照常運作：限流 / 帳號鎖定 / 快取 fail-open，黑名單 fail-closed。改變的只有失敗所需時間，從 0.5 秒變成約 0 ms。
- `REDIS_BREAKER_RESET_SECONDS`（5）秒後 → **HALF_OPEN**：只放一個探測請求，其他請求仍直接失敗；探測成功 → CLOSED，失敗 → 再 OPEN 一輪。
- **不算失敗的情況**：
  - Redis 回錯誤（NOSCRIPT、NOPERM、WRONGTYPE）：Redis 活著，算成功。
  - 呼叫端取消（例如 readiness 的 `wait_for` 逾時）：不計入成敗。
  - OPEN 前就送出、OPEN 後才回來的請求：不影響狀態，避免 Redis 時好時壞時反覆開關。
- **實作方式**：`BreakerRedis` 繼承 `redis.asyncio.Redis`，攔截 `execute_command` 與 pipeline 的 `execute`。Lua script（EVALSHA / SCRIPT LOAD）也經過它，呼叫端程式完全不用改。breaker 包在 redis-py 的 retry 外面：一次邏輯呼叫只算一次失敗。
- **log**：OPEN 期間每個請求都會走一次「Redis 不可用」的 warning 分支。handler 上的 filter 濾掉帶 `CircuitOpenError` 的紀錄，只留 breaker 的開啟 / 恢復紀錄；指標照常計數。實測一次 10 秒故障，app1 只輸出 23 筆 Redis warning。
- **觀測**：
  - `redis_circuit_state{redis}`（gauge，`livemax`：任一 worker 開啟就顯示開啟）
  - `redis_circuit_opened_total`、`redis_circuit_rejected_total`
  - 新告警 `RedisCircuitOpen`：下方實測中狀態 / 快取兩台都有觸發（firing）

**實測**（`docker pause` 讓 Redis 不回應 10 秒；4 個 client 連續登入、16 個 client 交替 `GET /cart/` 與商品詳情；壓測設定下 app 限流豁免，登入只有 2 次 Redis 呼叫，正式設定是 3 次）

| 情境 | 項目 | 沒有 breaker | 有 breaker |
|---|---|---|---|
| 正常 | 登入 p50 / `GET /cart/` p50 | 753 ms / 27 ms | 718 ms / 29 ms |
| **狀態 Redis 卡住** | 登入 p50 | **1,308 ms**（+555 ms） | **589 ms**（不受影響） |
| | `GET /cart/`（黑名單 fail-closed） | 503，p50 **507 ms** | 503，p50 **12 ms** |
| | 10 秒內完成的 cart + 詳情請求 | 640 | **5,782**（9×） |
| | `/health/ready` | 503，509 ms | 503，5 ms（`CircuitOpenError`） |
| **快取 Redis 卡住** | `GET /cart/` p50（使用者快取讀寫各逾時一次） | **1,045 ms** | **36 ms**（改查 DB） |
| | 商品詳情 p50 | **1,023 ms** | **13 ms** |
| | 10 秒內完成的 cart + 詳情請求 | 160 | **5,072** |
| 恢復（解除 pause 7 秒後） | | 全部正常 | 全部正常；1,427 個 cart 請求中 2 個 503（探測進行中同時到達的請求） |

- 每個 worker 在開啟前仍要付出 5 次逾時；每 5 秒一次的探測也會讓一個請求等 0.5 秒。這是 cart p95 / max 仍有 0.5～1 秒的原因。
- 已知限制：breaker 只看「連續」失敗。Redis 若一半成功一半逾時，可能永遠達不到門檻。之後可改成滑動視窗的失敗率。

#### PgBouncer

**問題**：每個 uvicorn worker 各有一個 SQLAlchemy pool（10 + overflow 10）。PostgreSQL 連線數 = 容器數 × workers × 20，2 容器時已達 80 / 100。
- 多加一個 app 容器就超過 `max_connections`，新連線直接 `FATAL: too many clients`。
- 每條閒置的 PostgreSQL 連線都是一個 backend process，佔記憶體與 snapshot 成本。

**做法**：
- 新增 `pgbouncer` 服務（`edoburu/pgbouncer:v1.26.1-p0`，**transaction pooling**），app 與 order_expirer 改連 `pgbouncer:6432`。
- PostgreSQL 端 `default_pool_size = 20`（4 核 DB），`max_db_connections = 40` 為硬上限；`max_client_conn = 1000`。
- `query_wait_timeout = 10`：排隊快速失敗，不用預設的 120 秒。
- **prepared statement**：asyncpg 一律使用 protocol-level prepared statement。PgBouncer ≥ 1.21 的 `max_prepared_statements = 200` 會在 client 換到不同 server 連線時自動重新 prepare，app 不必關閉 statement cache。實測 0 筆 prepared statement 錯誤。
- **`plan_cache_mode`**：原本由 asyncpg 在 startup packet 帶入（`server_settings`），但 PgBouncer 會拒絕未知的 startup 參數。改為 migration 0006 `ALTER DATABASE … SET plan_cache_mode = force_custom_plan`。
  - **部署時發現**：`ALTER DATABASE` 只對之後的新連線生效，PgBouncer 在 migration 前建立的 server 連線仍是 `auto`。實測經 PgBouncer `SHOW plan_cache_mode` 回 `auto`，重啟 PgBouncer 後才是 `force_custom_plan`。
  - 因此 app 啟動時會抽查一條連線，不對就在 log 留 warning；README 也寫明「migration 後重啟 pgbouncer」。
- **migration 直連**：`DATABASE_MIGRATION_HOST=postgres_master`。長時間持有鎖的 migration 與 `CREATE INDEX CONCURRENTLY` 不經 PgBouncer。
- **帳密**：`start-pgbouncer.sh` 依 Docker secrets 在 `/tmp` 產生 userlist（0600）。PgBouncer 要以同一組密碼向 PostgreSQL 做 SCRAM，所以必須存明文，只存在容器內的 `/tmp`（不在主機的 git 目錄或映像中）。
- **監控**：新增 `pgbouncer_exporter` 與唯讀統計帳號 `pgbouncer_stats`，只能執行 SHOW，不能 PAUSE / SHUTDOWN，也連不到業務資料庫。
  - 密碼以 pgpass 檔提供，連線字串不含密碼。lib/pq 會忽略群組 / 其他人可讀的 pgpass（secret 檔為 0444，compose 的 secret `mode` / `uid` 對檔案型 secret 無效，實測確認），因此 entrypoint 先複製成 0600 再啟動。
  - 新增 secrets：`pgbouncer_stats_password`、`pgbouncer_exporter_pgpass`；3 個相關容器的 `docker inspect` 中都找不到任何機密。
- **新告警**：`PgBouncerDown`、`PgBouncerClientsWaiting`（client 排隊超過 1 秒）。

**前後對照**（壓測設定、50 users、30 秒；每輪前把壓測帳號的購物車重設為 10 項）

| 場景 | 直連 | 經 PgBouncer | PostgreSQL CPU（直連 → PgBouncer） |
|---|---|---|---|
| `GET /cart/` | 719 RPS | 761 RPS | 45% → 30% |
| `POST /cart/items` | 627 RPS | 618 RPS | 57% → 47% |
| 下單（`POST /orders/`） | 125–133 RPS（2 次） | 115–129 RPS（3 次） | 約持平 |
| 無限捲動（cursor，DB 讀取） | 1,290 RPS | 1,358 RPS | 40% → 26% |
| 搜尋 | 1,162 RPS | 1,171 RPS | 81% → 67% |
| PostgreSQL 連線數 | 43–63 | **22** | |
| PgBouncer 自身 CPU | — | 11–16% | |

- 單機兩個容器時，吞吐量大致持平（± 5%，在誤差範圍內）。PostgreSQL CPU 下降 10–15 個百分點，backend 數從 63 降到 22，省下的是 PostgreSQL 在大量 backend 間切換的成本。
- 下單略低（約 −5%，與 run-to-run 誤差同量級）。原因推測是 20 條 server 連線上的列鎖等待會佔住 server 連線，加上 transaction pooling 多一跳網路來回。若成為瓶頸，可調高 `default_pool_size`。

**擴充情境**（4 個 app 容器 × 2 workers，每個入口 150 users 同時打搜尋，40 秒）

| | 直連 | 經 PgBouncer |
|---|---|---|
| 失敗請求 | **2,857**（`TooManyConnectionsError: sorry, too many clients already`） | **7**（app 端 pool 排隊逾時） |
| PostgreSQL 連線數 | 打滿 **100**；維運用的 `psql` 也連不進去 | 最多 **28** |
| 總吞吐量 | 1,024 RPS | 1,081 RPS |

**回歸驗證**（全部經 PgBouncer）
- Idempotency 整合測試 18 項 ✅：含「撞唯一索引 → rollback → 查既有訂單」的併發路徑。
- 買家取消 vs expirer 競態：每筆恰好取消一次，庫存完整歸還；0 deadlock。
- 搶購 50 件：0 超賣。
- 商品快取 / cursor 端對端 22 項 ✅。
- 單元測試 235 passed（新增 10 項 breaker 測試，含以「接受連線但不回應」的假 Redis 實測延遲）。

**已知限制**
- transaction pooling 下不能依賴 session 狀態：`SET`、advisory lock、`LISTEN`、`WITH HOLD` cursor。目前程式都沒有使用，新增時請改用 `SET LOCAL` 或資料庫層設定。
- PgBouncer 是單一 process 的單點：掛掉時所有 DB 存取失敗（`PgBouncerDown` 告警）。正式環境可跑兩個實例，或改用 `so_reuseport` 多 process。
- PostgreSQL 的 `pg_stat_activity` / log 看到的 client 位址都是 PgBouncer，要追查來源請用 `application_name`。

### 7.21 登入 bcrypt 吞吐、Alertmanager

#### 登入（bcrypt）

**問題**
1. **吞吐上限**：bcrypt cost 12 每次約 229 ms 純 CPU（單核實測），4 顆 CPU 理論上限約 17 login/s，實測 16.1 login/s（20 users，p50 1.2 s）。
2. **登入尖峰拖垮整站**：bcrypt 原本丟進 FastAPI 預設 threadpool（每個 worker 40 條執行緒）。40 個 client 連續登入時，數十個 bcrypt 同時搶 CPU，同時段的**商品詳情從約 1,700–1,900 RPS 掉到 177 RPS、p50 180 ms**，登入本身 p50 也拉長到 2.9 s。B1 修正只把 bcrypt 移出 event loop，沒有限制它能吃多少 CPU。
3. **帳號探測**：帳號不存在時直接回 401、不做 bcrypt，比密碼錯誤快一個 bcrypt 的時間。量回應時間就能判斷帳號是否存在。

**做法**（`app/utils/security.py`、`app/routers/auth.py`）
- **專用、低優先權的執行緒池**：
  - Linux 的 nice 是 per-thread。執行緒初始化時把 nice 設為 `PASSWORD_HASH_NICE`（預設 5），不需要特權。
  - CPU 有空時 bcrypt 照樣吃滿，純登入吞吐不變；API 請求需要 CPU 時，排程器優先給 nice 0 的 event loop。
- **名額與卸載**：
  - 每個 worker 同時最多 `PASSWORD_HASH_THREADS`（2）個 bcrypt。
  - 等待名額超過 `PASSWORD_HASH_QUEUE_TIMEOUT`（2 s）回 `503` + `Retry-After`，不讓登入在 app 內無限排隊（client 逾時重送只會讓佇列更長）。
  - 名額在例外時也會釋放（有測試）。
- **cost 可調、自動遷移**：
  - `BCRYPT_ROUNDS`（10–15，預設維持 12）。
  - 登入成功時若雜湊的 cost 與設定不同，以新 cost 重新雜湊並寫回；失敗只記錄，不影響登入。
  - 實測改成 10 後，200 個壓測帳號登入一輪就全部從 `$2b$12$` 變成 `$2b$10$`，改回 12 再登入一輪又全部變回。
- **帳號不存在也做一次 bcrypt**：對每個 process 產生一次的 dummy hash 做驗證。實測帳號不存在 232 ms、密碼錯誤 241 ms。
- 雜湊格式錯誤的舊資料視為驗證失敗，不再 500；移除原本的 `print()`。
- **指標**：`password_hash_duration_seconds`、`password_hash_queue_wait_seconds`、`password_hash_rejected_total`、`password_rehashed_total`；告警 `LoginHashingSaturated`。

**實測**（壓測設定、30 秒；Login 類別為 0 等待時間的連續登入，屬於極端情境）

| 場景 | 修改前 | nice 0（只限名額） | **nice 5（預設）** | nice 10 |
|---|---|---|---|---|
| 純登入 20 users | 16.1 login/s、p50 1.2 s | — | 16.6 login/s、p50 1.1 s | 16.3 login/s |
| 登入 40 + 商品詳情 40：詳情 | **177 RPS、p50 180 ms** | 724 RPS、p50 39 ms | **978–1,172 RPS、p50 25–29 ms** | 1,260 RPS、p50 20 ms |
| 同上：成功登入 | 12.9 /s（全部成功，p50 2.9 s、p99 4.6 s） | 8.3 /s（其餘 503） | 5.2–5.7 /s（其餘 503） | 3.5 /s |
| 登入期間 `/health` | — | — | 4,233 RPS、p99 16 ms | — |

- 修改前，登入尖峰時登入「全部成功但很慢」，其他 API 一起崩。修改後其他 API 維持正常速度的 60%+，登入在名額內正常完成，超出的快速回 503 請 client 稍後重試。
- `PASSWORD_HASH_NICE` 是「登入 vs 其他 API」的取捨旋鈕，數字越大越偏向其他 API。預設 5 取中間值。
- 0 等待時間、40 個並發登入相當於每秒數十次的持續登入。真實尖峰中 nginx 與 app 的 per-IP 登入限流會先擋掉大部分（7.7）。

**提高登入吞吐唯一有效的手段是 cost 或 CPU**（bcrypt 本身就是設計成慢）：

| `BCRYPT_ROUNDS` | 單次驗證 | 純登入 20 users | 混合（登入 + 詳情） |
|---|---|---|---|
| 12（預設） | 229 ms | 16.6 login/s、p50 1.1 s | 成功登入 5.2–5.7 /s、詳情 978–1,172 RPS |
| 10 | 58 ms | **61.1 login/s、p50 320 ms** | 成功登入 21 /s、詳情 925 RPS |

- 改成 10 的代價：資料庫外洩時，離線破解每個密碼的成本降為 1/4。OWASP 建議 bcrypt cost 下限為 10。
- 預設維持 12，要不要調整交由安全政策決定；只要改環境變數，既有帳號會在登入時逐步遷移。另一個選項是水平擴充 app 容器（bcrypt 吞吐與 CPU 數成正比）。

#### Alertmanager

**問題**：22 條告警規則只會出現在 Prometheus 的 Alerts 頁面，沒有任何人會收到通知。

**做法**（`docker/observability/alertmanager.yml`、`start-alertmanager.sh`）
- 新增 `alertmanager` 服務（`prom/alertmanager:v0.28.1`，只綁 127.0.0.1:9093）。Prometheus 透過 `alerting` 設定把告警送過去，並抓取它的 metrics。
- **分組**：`group_by: [alertname, severity]`，兩台 app 同時異常只發一則。critical 等 10 秒、每小時提醒；warning 等 30 秒、每 4 小時提醒；`send_resolved` 開啟。
- **抑制**：
  - `RedisCircuitOpen` → `RedisErrors`
  - `PgBouncerDown` → DB 連線池 / 5xx / 延遲 / PgBouncer 排隊告警
  - `AppInstanceDown` → 同一台的 DB 連線池告警
- **Slack webhook 放在 Docker secret**（`api_url_file`），不寫進設定檔。
  - `generate_secrets.sh` 預設建立空檔，這時啟動腳本會拿掉 Slack 區塊：告警仍會進 Alertmanager，可查看、靜音，只是不送出，log 會提示。
  - 啟動前以 `amtool check-config` 驗證設定，錯誤時容器起不來，不會帶著壞設定默默運作。
- **監控告警管線本身**：`AlertmanagerDown`、`AlertmanagerNotificationsFailing`。

**端對端驗證**：以模擬的 Slack webhook 接收端（區網內的 HTTP server）實際接收通知。過程中暫停狀態 Redis 60 秒、持續送 1,000 個已登入請求。

| 時間 | 事件 |
|---|---|
| 11:14:09 | 暫停 Redis |
| 11:14:49 | 收到 `[FIRING:1] RedisCircuitOpen（critical）`，內容含 summary 與 `redis=state` |
| 同時 | `RedisErrors`（token_blacklist）在 Prometheus 為 firing；Alertmanager 中為 **suppressed**（被 `RedisCircuitOpen` 抑制），沒有送出 |
| 11:15:09 | 恢復 Redis |
| 11:19:49 | 收到 `[FIRING:1] High5xxRate（critical）`：事故期間 1,000 個請求回 503，5 分鐘比例超過 1%，屬於正確觸發 |
| 11:24:49 | 收到兩則 `[RESOLVED]`（`High5xxRate`、`RedisCircuitOpen`） |

- 空 webhook 模式：啟動 log 顯示「alerts are visible in Alertmanager but no notifications are sent」，設定驗證 SUCCESS。
- `promtool check rules`：22 條規則 SUCCESS（新增 `LoginHashingSaturated`、`AlertmanagerDown`、`AlertmanagerNotificationsFailing`）。
- 單元測試 245 passed（新增 10 項：cost 解析與重新雜湊、低優先權執行緒、名額上限與 503、例外時釋放名額、帳號不存在時的時間一致性、登入路由的 dummy bcrypt / 重新雜湊 / 重新雜湊失敗不影響登入）。

**已知限制**
- 通知管道目前只有 Slack。Email、PagerDuty 可在 `receivers` 增加，密碼同樣放 Docker secret（`smtp_auth_password_file` 等）。
- 沒有 dead man's switch。Prometheus 或 Alertmanager 整個掛掉時，`AlertmanagerDown` 也送不出去，需要外部服務接收一條永遠 firing 的 Watchdog 告警。
- 執行緒的 nice 只在 Linux 有效（其他平台照常運作，只是不降低優先權，並記錄 warning）。

### 7.22 集中式 log、認證的 Redis 成本

#### 集中式 log（Loki + Alloy）

**問題**：log 只存在各容器的 `docker logs`。容器重建後就消失（7.x 的 A/B 測試遇過），也無法跨服務查詢；Docker 預設的 json-file 不限大小，長期執行會塞滿磁碟。

**架構**
```
各容器 stdout → Docker json-file（每容器 5 × 10 MB 輪替）→ Alloy（讀檔、解析）→ Loki（保留 7 天）→ Grafana
                                     ↑ 容器清單：docker-socket-proxy（只放行 GET）
```
- **Label 設計**：`service`、`container`、`stream`、`level`（app / PostgreSQL）。`request_id` 放 structured metadata（app）或用 `|=` 搜尋，不當 label，否則每個請求一條 stream。
- **各服務的處理**：app 的 JSON 取出 level / logger / request_id 等欄位；PostgreSQL 把 ERROR + DETAIL + STATEMENT 合併成一筆；nginx 的等級改由 nginx 自己寫入（`map $status $log_level`），Loki 自動辨識為 `detected_level`。
- **log 告警**（Loki ruler → 同一個 Alertmanager）：`AppErrorLogs`、`PostgresErrorLogs`、`PostgresSlowQueries`。Alertmanager 抑制：5xx / PgBouncer / Redis 斷路器 / app 掉線時不送 `AppErrorLogs`。
- **管線監控**（Prometheus，規則總數 26）：`LogPipelineDown`、`LogsDropped`、`LogIngestionStalled`、`LokiRuleEvaluationFailing`。
- Grafana 新增 Loki 資料源與「E-commerce Logs」dashboard：等級分布、各服務 ERROR 量、request_id 追蹤、ERROR / WARNING、PostgreSQL 慢查詢。

**收集成本：第一版讓滿載吞吐掉了 18–22%**

壓測 `ProductDetailHot` 50 users（每個請求一行 nginx access log，約 2,300–3,200 行/秒），同一時段交替量測：

| 收集方式 | RPS | Alloy CPU | 其他 |
|---|---|---|---|
| 不收集（Alloy 停止） | 2,799 / 3,034 / 3,152 / 3,173 | — | |
| A. Docker API 串流 + 每行解析（第一版） | 2,301 / 2,381 / 2,414 | 24–33% | socket-proxy 6–7%、dockerd（主機程序，未計入） |
| B. Docker API 串流、不解析 | 2,644 | 14% | socket-proxy 7% |
| C. 直接讀 json-file、不解析 | 2,841 | 7% | — |
| D. 讀 json-file + 每行解析 | 2,646 | 18% | — |
| **E. 讀 json-file，只解析 app / PostgreSQL（最終版）** | **3,012 / 3,201 / 3,149** | **7%** | — |

- 第一版與不收集同時段比較：2,301 vs 2,799（-18%）、2,381 vs 3,034（-22%）。最終版：3,201 vs 3,152、3,149 vs 3,173，差距在量測誤差內。
- 成本拆解：讀取（Docker API 經 dockerd 與 proxy 串流，約為直接讀檔的 3 倍 CPU）與解析（nginx 每行 JSON 解析加樣板推算等級，約 0.11 顆 CPU）各佔一半。
- 解法：讀檔掛載 `/var/lib/docker/containers`（唯讀），socket proxy 只用來取得容器清單；nginx 的等級改由 nginx 寫入，量大的 nginx log 完全不經 Alloy 解析。量少的 app（平常只有 WARNING 以上）與 PostgreSQL 照常解析。
- 這台壓測機與服務在同一台 4 核心主機上，任何額外的 CPU 都直接反映在吞吐上；正式環境的收集成本也和 log 行數成正比，所以同樣適用。

**功能驗證**
- request_id 追蹤：停掉 PgBouncer 製造 500，以回應 header 的 `X-Request-ID` 查 `{service=~".+"} |= "<id>"`，得到 nginx access log（ERROR）、app 的 `Unhandled exception` 堆疊與 app access log 三筆。
- PostgreSQL：`select 1/0`、違反 NOT NULL 的 INSERT 各成為一筆 `level=ERROR` 的 log，內含 DETAIL 與 STATEMENT。
- log 告警：上述 30 筆 500 讓 `AppErrorLogs`（app1、app2）觸發並送進 Alertmanager。同一事件 `High5xxRate` 沒有觸發，因為 5 分鐘內 5xx 比例與持續時間都沒到門檻。log 告警正好補上這類「短暫但明確」的錯誤。
- Loki 停機約 80 秒，期間產生 50 筆帶標記的請求。恢復後 50/50 筆都在 Loki，Alloy 重試 7 次，`loki_write_dropped_entries_total` 為 0。
- Alloy 重啟不重送（以某筆 nginx log 計數，重啟前後都是 1 筆）。

**集中式 log 上線後馬上抓到的問題：JIT 讓新連線的第一次查詢多花 0.2–1.1 秒**

- Loki 顯示 3 小時內所有超過 200 ms 的 SQL（56 筆，201–548 ms）都是同一條：asyncpg 在每條新連線第一次遇到 enum 型別（`userrole`、`orderstatus`）時送出的型別查詢（`WITH RECURSIVE typeinfo_tree`）。時間點都在 app 重啟時。
- EXPLAIN ANALYZE：planner 對這條系統目錄查詢的成本估計是 910,099，遠超過 `jit_above_cost`（100,000），於是觸發 JIT，把 162 個函式編譯成機器碼：

| | 執行時間 |
|---|---|
| `jit = on` | 631–1,115 ms（Inlining + Optimization + Emission） |
| `jit = off` | **0.24 ms** |

- 修正：migration 0007 `ALTER DATABASE … SET jit = off`（與 0006 相同方式，經 PgBouncer 的連線也套用）。本專案是 OLTP，查詢都是毫秒級，JIT 只對長時間的分析查詢有幫助；需要時可在該連線 `SET jit = on`。
- app 啟動檢查（`_check_database_settings`）一併檢查 `jit`：migration 前啟動時正確發出 warning，migration 並重啟 pgbouncer 後不再出現。
- 效果：之後兩次 app 重啟，PostgreSQL 再也沒有超過 200 ms 的 SQL（之前每次重啟 5–16 筆）。重啟後 40 個並發首批已登入請求，最大延遲 972 / 1,188 ms → 797 / 818 ms（其餘是建立連線等冷啟動成本）。
- 另外發現：Docker json-file 會把超過 16 KB 的單行 log 切成多筆，因此 Loki 中這條長 SQL 不完整。需要完整 SQL 時請查 `pg_stat_statements`。

#### 認證的 Redis 成本（backlog：「Auth Redis pipeline」）

**原計畫**：每個已登入請求查兩次 Redis（狀態 Redis 的黑名單 EXISTS、快取 Redis 的使用者 GET），計畫合併成一次來回。兩者在不同的 Redis 上（7.18 拆分），不能用同一個 pipeline，所以第一版改成兩台並行查詢。

**A/B 結果：並行版反而變慢**

| 版本（50 users，30 秒 × 2 輪） | `/auth/me` RPS | `/cart/` RPS |
|---|---|---|
| 原版（依序 EXISTS → GET） | 2,602 / 2,627 | 736 / 688 |
| 並行版（兩台同時送出） | 2,419 / 2,311（**-9%**） | 620 / 614（**-13%**） |

**原因：Redis 的成本不在網路，在 client 端 CPU**

在 app 容器內直接量測（每次操作的 CPU，`inflight` = event loop 上同時進行的操作數）：

| 操作 | inflight=1 | inflight=32（接近負載） |
|---|---|---|
| 1 條指令 | 91 µs | 46–49 µs |
| 2 條依序（原版） | 197–217 µs | 101–105 µs |
| 2 條並行（task / gather） | 159–168 µs | **132–139 µs** |
| 2 條 pipeline（同一台） | 100–102 µs | **56–64 µs** |
| 2 條依序 + hiredis 2.4 / 3.1 | 176–187 µs | 97–101 µs |

- 各項的 wall time 與 CPU time 幾乎相同：容器內的 Redis 來回只要數十 µs，每條指令的成本幾乎全是 redis-py 在 client 端處理指令的 CPU。
- 並行只在閒置時省延遲（inflight=1：207 → 162 µs）。負載下 event loop 本來就忙，多建 task 只是多花 CPU（+30 µs）。
- hiredis（C 語言 parser）只快 3–8%：回應很小，成本不在解析。不值得多一個依賴。
- 結論：要省就要「少送指令」，而不是「同時送」。

**最終做法**
1. **每個 worker 的記憶體 L1 使用者快取**（`USER_LOCAL_CACHE_TTL`，預設 5 秒）：命中時不問快取 Redis，也不必解析 JSON。黑名單仍然每次都查，登出立即生效。代價是停用帳號 / 改角色後，其他 worker 最多再接受 5 秒（快取 Redis 本來就有 60 秒 TTL；`invalidate_user_cache` 會清掉快取 Redis 與本 worker 的 L1）。（§7.38 起停用 / 改角色立即生效。）
2. 黑名單與快取在同一台 Redis（未設 `REDIS_CACHE_HOST`）且 L1 未命中時：EXISTS + GET 放進一個 pipeline（101 → 56 µs）。
3. 兩台時維持依序呼叫，不並行。

`get_current_user` 每次的 CPU：**257 µs → 117 µs**（其餘主要是 JWT 解碼 31 µs）。

| 版本（50 users，30 秒 × 2 輪） | `/auth/me` RPS | p99 | `/cart/` RPS |
|---|---|---|---|
| 原版 | 2,342 / 2,646 | 67 / 53 ms | 614 / 726 |
| **L1 版** | **2,979 / 3,225（+24%）** | **51 / 46 ms** | 684 / 734（+6%，`/cart/` 主要受 DB 限制） |

- L1 命中率：壓測 3 分鐘內 local 121,952、Redis 1,917、DB 94 次，**98.4%**（指標 `auth_user_lookup_total{source}`）。

**同時修正：refresh token 並發重用**
- 原本 refresh 先 `EXISTS` 檢查黑名單、再 `SET` 加入黑名單：兩次來回，且同一個 refresh token 並發送出時，兩個請求會同時通過檢查，各自換到一組新 token。被竊取的 refresh token 因此可以和合法使用者並存。
- 改成一條 `SET … NX`：Redis 保證只有一個請求成功，其餘回 401；也少一次來回。單元測試以 5 個並發 refresh 驗證只有 1 個成功。
- 登出時 access + refresh token 兩條 `SET` 改用一個 pipeline 送出。

**測試**：單元測試 259 passed（新增 14 項）：
- L1 命中只剩黑名單查詢；L1 命中時已登出的 token 仍被拒、黑名單故障仍回 503。
- L1 過期與失效；容量上限與停用設定。
- 同一台 Redis 時走一個 pipeline，以及 pipeline 中 GET 失敗、EXISTS 失敗、連線失敗三種故障。
- 登出 pipeline；`SET NX` 只成功一次；5 個並發 refresh 只成功 1 個；refresh 在 Redis 故障時回 503。
- 啟動時的資料庫設定檢查。
- Redis ACL 測試涵蓋新的指令路徑（`SET NX`、pipeline）。

**已知限制**
- 單機 Loki、檔案系統儲存；多台主機或長期保存需改用物件儲存，並把 Alloy 改為每台主機一個。
- Alloy 的磁碟 WAL 在 v1.22 仍屬 experimental，未啟用：Loki 停機超過約 10 分鐘（重試用盡）的 log 會遺失，`LogsDropped` 告警會觸發。
- Alloy 掛載的 `/var/lib/docker/containers` 也有各容器的設定檔（含環境變數）。本專案的機密都走 Docker secrets，環境變數裡只有檔案路徑。
- L1 快取的 User 物件會被同一個 worker 的多個請求共用，呼叫端不可修改它。

### 7.23 混合賣家訂單拆單、唯讀副本

#### 拆單（checkout → 每個賣家一筆訂單）

**問題**：一次結帳只產生一筆訂單，購物車含多個賣家的商品時，這筆訂單由多個賣家共有：
- 賣家無法各自出貨 / 取消。先前只能限制「只有所有商品都屬於自己的賣家能改狀態」，跨賣家訂單只能由管理員處理。
- 一個賣家缺貨取消，整筆（含其他賣家的商品）一起取消、一起退款。
- 賣家查看訂單要先 join `order_items → products` 才知道是不是自己的。

**做法**
- 新表 `checkouts`（一次結帳：買家、總金額、地址、Idempotency-Key），`orders` 加上 `checkout_id`（NOT NULL）與 `seller_id`。
- 下單時依 `product.seller_id` 分組，每個賣家一筆訂單，同一個交易內建立。任一賣家庫存不足，整筆結帳失敗。
- SQL 數：一次 flush 寫入結帳、所有訂單（multi-row INSERT）、所有明細，固定 **6 條**（7.13 為 5 條，多一條 INSERT checkouts），與賣家數、品項數無關。
  實測 4 個賣家、5 個品項：BEGIN、DELETE 購物車、SELECT … FOR UPDATE、UPDATE 庫存、INSERT checkouts、INSERT orders、INSERT order_items、COMMIT，
  加上帶 Idempotency-Key 時的 1 條查詢。
- 付款以結帳為單位：一條 `UPDATE orders … WHERE checkout_id = ? AND status = 'pending' AND created_at > now() - 期限 RETURNING id`。
  已被買家取消的賣家訂單不會被收款。
- 權限：賣家只看 / 只改 `seller_id` 為自己的訂單（直接比對欄位，不再 join）；新增 `GET /orders/sold`。
- 冪等：Idempotency-Key 改存在結帳上，重送回傳同一筆結帳與其下所有訂單。

**Migration 0008**（線上資料 101,319 筆訂單，6.3 秒）
- 每筆既有訂單建立一筆 1:1 的結帳（id 相同、`CHK-` + 原編號），並回填 `seller_id`：只有單一賣家的訂單填該賣家，跨賣家舊訂單為 NULL（實測 1 筆）。
- 外鍵以 `NOT VALID` 加入再 `VALIDATE`，索引以 `CREATE INDEX CONCURRENTLY` 建立，避免長時間鎖表。
- 驗證：101,319 筆訂單都有結帳、`checkout_id = id`；外鍵驗證通過、索引皆有效。

**端到端驗證**（19 項全部通過）
- 3 個賣家的結帳 → 3 筆訂單，金額 130 / 100 / 21，結帳總額 251。
- 同一個 Idempotency-Key 重送回傳同一筆結帳；其他買家查詢回 404。
- 賣家看得到自己的訂單，看不到同一次結帳中其他賣家的訂單（404）；`/orders/sold` 只列出自己的。
- 一次付款付清 3 筆；再付一次回 400。賣家可以處理自己的訂單，碰不到別人的（404）。
- 買家取消賣家 2 已付款的訂單 → 退款；其他兩筆不受影響，只有賣家 2 的庫存歸還。

**並發一致性**：100 組「付整筆結帳」與「取消其中一筆」同時送出：
- 56 組先取消（該筆不收款）、37 組先付款後取消（標記退款）、7 組取消回 409（請重試）。
- 庫存精確對帳，沒有任何「已取消卻收款」的訂單。

#### 唯讀副本（read replica）

**架構**
- `postgres_replica`：串流複寫的 hot standby。第一次啟動自動 `pg_basebackup`（10 萬商品 + 10 萬訂單約 3 秒），以實體複寫 slot 持續串流。
- PgBouncer 新增 `ecommerce_replica` 資料庫，app 另一個 engine / pool 連它。
- 只有商品列表 / 搜尋走副本（`replica_read`）。購物車、訂單、登入、商品詳情維持主庫，避免 read-your-writes 問題與快取回填舊資料。

**落後判斷**：第一版以 `now() - pg_last_xact_replay_timestamp()` 計算落後，實測會嚴重高估：
主庫閒置 70 秒後的第一筆 UPDATE，副本其實只慢幾毫秒，卻被算成 **70.7 秒**，立即判定不可用。
改為取兩個上界中較小者：
1. 距最後重播交易的時間；
2. 連續觀察到「沒追上」的時間 + 1 個探測間隔。

| 情境 | 1 | 2 | 結果 |
|---|---|---|---|
| 主庫閒置後的第一筆寫入 | 70 秒（高估） | 1 秒 | 1 秒，不誤判 |
| 持續大量寫入（每一瞬間都差一點） | 毫秒級 | 持續累積（高估） | 毫秒級，不誤判 |
| 重播真的卡住 | 增加 | 增加 | 正確判定 |

實測暫停副本重播（`pg_wal_replay_pause()`）並持續寫入：落後依序 2 → 3 → 5 秒，第 5 秒切到主庫；恢復重播後 1 秒內切回副本。

**故障切換**（20 並發持續搜尋，第 10 秒 `docker kill` 副本，第 28 秒重新啟動）
- 17,654 個請求，**0 失敗**。kill 後 52 ms 偵測到（在副本上失敗的查詢當場改到主庫重跑），副本啟動 14 秒後自動切回。
- 第一次測試有 2 個 500，查明是 fallback 到主庫時，用到了先前重啟 PgBouncer 留下的失效連線（`pool_pre_ping` 關閉時的已知行為，見 7.20），與副本無關；重測 0 失敗。

**A/B**（4 核心單機，主庫與副本在同一台；60 users，30 秒 × 2 輪，交錯執行；off = 停掉副本，app 自動改查主庫）

純搜尋（50 users）：

| | 搜尋 RPS | 主庫 CPU | 副本 CPU |
|---|---|---|---|
| 副本 on | 1,176 / 1,254 | 0% | 65–66% |
| 副本 off | 1,159 / 1,153 | 62–63% | — |

- 吞吐只多 1–9%：瓶頸是 app CPU（2 個容器各約 115%），不是資料庫。

搜尋 + 下單同時進行（各 30 users）：

| | 下單 RPS | 下單 p95 / p99 | 搜尋 RPS | 搜尋 p95 | 主庫 CPU |
|---|---|---|---|---|---|
| 副本 on | 68.7 / 71.2 | 270–280 / 350–390 ms | 669 / 678 | 79–82 ms | 31% |
| 副本 off | 58.9 / 56.7 | 420–500 / 660–720 ms | 518 / 578 | 120 ms | 79–84% |

- 副本真正的價值是**隔離**：搜尋不再和下單交易搶主庫 CPU。下單 RPS 增加 20%、p99 下降約 47%，搜尋 RPS 增加 21%。
- 同一台機器上兩個 PostgreSQL 共用 4 核心；副本放在另一台主機時效果會更大。

**監控與告警**
- 指標：`db_replica_healthy`（livemin）、`db_replica_lag_seconds`（livemax）、`db_replica_reads_total{target=replica|primary_unhealthy|primary_error}`；
  `db_pool_connections_in_use` 加上 `pool` label。
- 副本 exporter：`role` label 區分主庫 / 副本。
- 告警：`PostgresReplicaDown`、`PostgresReplicaNotServing`、`ReplicationSlotInactive`、`ReplicationSlotWalRetainedHigh`；
  Alertmanager 以 `PostgresReplicaDown` 抑制另外兩條。
- 實測停掉副本 150 秒：
  - `PostgresReplicaDown` firing。
  - `PostgresReplicaNotServing` 被抑制（suppressed）。
  - `ReplicationSlotInactive` 為 pending（for 5m）。
  - 恢復後全部 inactive。
- 驗證時發現並修正：order_expirer 也載入 metrics 模組，單程序模式下未設值的 `db_replica_healthy` 輸出 0，
  讓 `PostgresReplicaNotServing` 在副本正常時誤觸發；告警與 dashboard 改為只看 `job="app"`。

**安全**
- `replicator` 只有 REPLICATION 權限。pg_hba 只允許它從網路建立 replication 連線。
- 副本的 `primary_conninfo` 不含密碼（由 `~/.pgpass` 提供，0600）。
- bootstrap 時 `ALTER ROLE … PASSWORD` 的 session 關閉 `pg_stat_statements.track_utility` 與語句 log，明文密碼不會留在統計或 log 中。
- 驗證方式：在主庫的 `pg_stat_statements` 與 log 中搜尋密碼，皆無結果。

**測試**：單元測試 277 passed（7.22 為 259）。新增項目：
- 拆單 / 付款 / 權限相關 6 項（另更新既有的下單、冪等、權限測試以符合新格式）。
- 副本相關 12 項：
  - 健康規則：未串流、promote、探測失敗、逾時。
  - 落後估計的兩種高估情境，以及真的卡住的情境。
  - 副本失敗後改查主庫並標記不可用。
  - 程式錯誤不重試；SQL 錯誤在主庫照樣拋出。

**已知限制**
- 單一副本、無自動 failover：主庫故障時寫入中斷，需手動 promote 副本並修改 PgBouncer 設定。
- 副本長時間停機超過 `max_slot_wal_keep_size`（2 GB）時 slot 失效，需重建副本。
- `POST /orders/` 回應格式改變，屬於不相容變更，client 需同步更新。

### 7.24 秒殺架構、分散式追蹤

#### 秒殺（flash sale）

**問題（基準實測）**：熱門商品 1,000 件、5,000 個買家同時「加入購物車 → 結帳」（locust，經 nginx，限流豁免）：

| | 結果 |
|---|---|
| 賣出 1,000 件花費 | 16.0 秒（第一筆到最後一筆訂單） |
| 搶到的人等多久 | p50 12 秒、p95 16 秒 |
| 沒搶到的人等多久才知道 | p50 8.7 秒、p95 17 秒 |
| 錯誤 | 3,107 個加入購物車、410 個下單回 **503**（DB 連線池取不到連線，約佔 70% 請求） |
| CPU | app 每個容器約 164%，PostgreSQL 45% |

沒有超賣（條件式扣庫存是正確的），問題是**所有人排隊等同一個商品列鎖**：每筆結帳交易持有列鎖期間，
其他交易佔著 DB 連線等待，連線池耗盡後連帶其他 API 也 503。
（先前以單一 httpx 程序量到的「30 秒」是壓測端自己的瓶頸：單程序 50 並發只能送約 370 req/s，改用 locust 重測。）

**做法**：三段分離（`app/services/flash_sale.py`）。

1. **搶購只碰 Redis**：一個 Lua script 原子完成時間窗檢查（Redis `TIME`，所有 worker 同一個時鐘）、每人一件（set）、
   扣名額、`XADD` 到 stream，回 `202 + reservation_id`。最多 quota 個請求能進到下一段，其餘幾毫秒內得到 410 / 409。
   售完後各 worker 在 1 秒內直接回 410、不問 Redis。
2. **建單批次化**：`flash_sale_worker` 以 consumer group 讀 stream，每批（最多 500 筆）一筆交易：
   `UPDATE flash_sales SET sold = sold + n WHERE … AND sold + n <= quota`，加上三條多列 INSERT（checkouts / orders / order_items）。
   **不碰商品列**：建立活動時已從商品庫存預留 quota 件。
3. **結算**：`order_expirer` 在活動結束 30 秒後、`inflight = 0` 時，把 `quota - sold` 件還回商品庫存。

**一致性**
- DB 是帳本：`CHECK (sold <= quota)`、唯一索引 `(flash_sale_id, buyer_id)`。Redis 與 DB 不一致時只會少賣，不會超賣或一人多單。
- 至少一次處理：entry 在 commit 並回報結果後才 ack；`checkout.idempotency_key = "fs-" + reservation_id` 讓重複處理只回報既有訂單。
- 建單失敗（活動已結算等）時，名額與買家資格放回 Redis。
- 訂單成立後與一般訂單相同（付款、逾時取消、買家取消）；取消時庫存還回商品，不放回活動。

**實測**（同一台 4 核心主機，5,000 個買家、quota 1,000）

| | 一般結帳 | 秒殺（使用者快取冷） | 秒殺（使用者快取熱） |
|---|---|---|---|
| 所有人得到結果 | 19 秒 | **4.8 秒** | **3.4 秒** |
| 搶到的人 p50 / p95 | 12 / 16 秒 | 3.1 / 4.2 秒 | 1.8 秒 / — |
| 錯誤 | 約 70% 503 | **0** | **0** |
| 建立 1,000 筆訂單 | 16 秒 | **1.1 秒**（5 批；500 筆一批 523 ms） | — |
| PostgreSQL CPU | 45% | 23% | 13% |
| 超賣 / 一人多單 | 無 | 無（sold = 1,000、1,000 位不同買家） | 無 |

- 秒殺的端到端時間主要花在 app 的認證（冷快取時新使用者第一次請求要查 DB，2,142 條 SQL），不在搶購本身：
  熱快取時伺服器端 p50 101 ms、p99 627 ms。
- **售完之後的洪流**（50 users、20 秒）：4,180 req/s、p50 10 ms、p99 32 ms（對照 `/auth/me` 4,990 req/s）。
  96,434 次由本地快取回覆，只有 878 次問到 Redis。
- 壓測過程發現 nginx 預設 `worker_connections 1024` 在 5,000 個同時連線時直接拒絕（2,693 個連線失敗與部分 500），
  新增 `docker/nginx-main.conf` 調到 8192（`worker_rlimit_nofile 20000`）。

**故障與流程驗證**
- worker 停機期間 30 人搶購：全部 202、狀態 pending，剩餘名額正確（70）；worker 重啟後一批 72 ms 全部建單。
- **秒殺進行中 `kill -9` worker**（第一批 commit 之後），4 秒後重啟：重啟後先處理自己認領未 ack 的 entry，
  最終 sold = 1,000、1,000 位不同買家、1,000 筆結帳，無重複、無遺漏。
- 秒殺訂單付款 → paid（價格為活動價）；買家取消 → 商品庫存 +1。
- 結算：quota 100、賣出 30 → 結束 38 秒後歸還 70 件，商品庫存正確。
- 未開始 → 409；重複搶購 → 409；查詢他人的 reservation → 404。

**監控**：`flash_sale_purchases_total{outcome}`、`flash_sale_orders_total{outcome}`、`flash_worker_backlog`、
`flash_worker_batch_seconds`、`flash_sales_unfinalized_overdue`。告警：`FlashSaleWorkerDown`（抑制 `FlashSaleBacklog`）、
`FlashSaleBacklog`（有積壓且 2 分鐘沒有成功批次）、`FlashSaleOrdersFailing`、`FlashSaleNotSettled`。

**已知限制**
- 單一 Redis：Redis 故障時無法搶購（503）。已搶到、尚未建單的名額在 Redis 中（AOF 保存），Redis 資料遺失會遺失這些搶購。
- 每場活動每人一件；不支援購物車內混合秒殺與一般商品。
- 結果以輪詢取得（WebSocket / SSE 推播未實作）。

#### 分散式追蹤（OpenTelemetry + Tempo）

**架構**：app / worker / expirer → OTLP gRPC → Alloy（memory_limiter → tail_sampling → batch）→ Tempo（本機儲存、保留 3 天）→ Grafana。
app 的 JSON log 帶 `trace_id`，Loki 與 Tempo 資料來源互相連結；回應帶 `X-Trace-Id`。
秒殺的搶購請求把 `traceparent` 寫進 stream entry，worker 的批次 span 以 span link 連回（一個 span 不能有數百個父 span）。

**第一版：官方 instrumentation 的開銷**（4 種讀取請求混合、60 users、30 秒 × 2 輪交錯；app CPU 是瓶頸）

| 設定 | 吞吐量（req/s） | 相對關閉 |
|---|---|---|
| tracing 關閉 | 1,971 / 2,108 | — |
| 官方 FastAPI + SQLAlchemy + redis instrumentation，取樣 100% | 1,316 / 1,429 | **-32%** |
| 同上，取樣 10% | 1,625 / 1,653 | **-20%** |

只取樣 10% 仍降 20%，代表大部分成本與「有沒有記錄」無關。拆開量（取樣 10%）：只開 FastAPI -5%、只開 SQL + Redis -6%
（此時沒有父 span，client span 在 sampler 就被丟棄），三者同時開 -20%。py-spy 顯示熱點在
ASGI middleware（`asgi/__init__`、semconv 判斷、`urllib.parse` 處理排除路徑、為了取路由樣板再比對一次所有路由），
以及每個 SQL / Redis 呼叫即使父 span 不記錄，也先組好 attribute、解析 SQL 才交給 sampler。

**改為輕量 instrumentation**（`app/observability/tracing.py`，只依賴 OTel API / SDK / OTLP exporter）
- HTTP server span 在既有的 `ObservabilityMiddleware` 建立（路由樣板本來就算好了）；不取樣的請求不 attach context。
- SQL：在 SQLAlchemy cursor event 中，**先檢查父 span 是否記錄中**，否則直接返回。
- Redis：包裝 `redis.asyncio` 的 `execute_command` 與 `Pipeline.execute`，同樣先檢查；只記指令名，不記 key / 值。

| 設定 | 吞吐量（req/s） | 相對關閉 |
|---|---|---|
| tracing 關閉 | 1,943 / 2,033 | — |
| 輕量版，取樣 100% | 1,611 / 1,532 | **-20%**（官方版 -32%） |
| 輕量版，取樣 10% | 1,838 / 1,956 | **-4%**（官方版 -20%，與輪次間差異同一量級） |

取樣 100% 剩下的 20% 是 span 本身的成本：每個請求約 10 個 span（HTTP + SQL + Redis），在 Python 中建立、
在背景執行緒以 protobuf 編碼匯出，都要搶同一個 GIL。Alloy 約 0.08 顆 CPU、Tempo 0.02 顆。

**取樣策略**：兩種模式，以環境變數切換。
- **容量優先（預設）**：app 取樣 10%，Alloy 全部保留。開銷 -4%；偶發錯誤只有 10% 機率有 trace（仍有 log 與 metrics）。
- **排查**：app 取樣 100%，Alloy tail sampling 保留錯誤、慢於 500 ms、秒殺批次的全部 trace，其餘 10%。開銷 -20%。

**故障隔離**
- Alloy 停機 20 秒期間持續請求：18,397 個全部 200、p50 1.0 ms、p99 2.0 ms。
  exporter 在背景逾時（5 秒）後丟棄，每個 process 每 5 秒一行 ERROR log。
- Tempo 停機 170 秒（持續輕量流量、排查模式）：app 沒有任何匯出錯誤（app 只連 Alloy）；Alloy 重試 2 分鐘後丟棄 6,288 個 span，
  `TracingBackendDown` 與 `TraceSpansDropped` 都觸發（firing）。Tempo 啟動後約 40 秒內 Alloy 仍在 gRPC 重連退避，
  這段期間的 span 也被丟棄，之後恢復正常。
- 已知限制：Tempo 重啟時尚未寫成 block 的 WAL 會被移除（log：`failed to replay block. removing`），重啟前數秒的 trace 可能遺失。

**驗證**：Grafana Explore 可依 `X-Trace-Id` 開啟請求的完整時間軸（例如搶購：使用者黑名單 `EXISTS` → 使用者快取 `GET` →
活動 `SELECT` → `EVALSHA`，共 3.7 ms）；worker 批次 trace 含 SELECT ×3、UPDATE sold、INSERT ×3、回報 pipeline，並連回搶購的 trace；
Loki 中帶 `trace_id` 的 log 顯示「View trace」連結。

**測試**：單元測試 331 passed（7.23 為 277）。新增項目：
- 秒殺 38 項：
  - 搶購結果碼的對應、售完快取、Redis 錯誤 → 503；
  - 建立活動的驗證與預留庫存 SQL；
  - worker 的批次內去重、重複投遞回報既有訂單、`sale_closed` / `sale_not_found`；
  - 批次回報、放回名額、ack（含格式錯誤的 entry）；DB 失敗時不 ack；
  - 結算時有 inflight 跳過、歸還 `quota - sold`、Redis 不可用時停止。
- tracing 15 項：
  - 取樣規則；log 帶 trace_id；
  - server span 的名稱、接續上游 traceparent、錯誤與 5xx 標記、不取樣時下游不建立 span；
  - SQL / Redis span 只在父 span 記錄中時建立；Redis span 不記 key；
  - traceparent → span link。

### 7.25 秒殺 dashboard、告警系統的存活監控（Watchdog）

#### Grafana「E-commerce Flash Sale」dashboard

`docker/observability/grafana/dashboards/ecommerce-flash-sale.json`，三段對應秒殺的三段架構：
- **搶購**：搶到名額 / 回覆售完 / 本地快取比例 / 訂單建立 / 建單失敗 / 503 的數字；搶購結果與狀態碼的速率；秒殺 API p50 / p99。
- **建單**：worker 存活、backlog、距上次迴圈、批次錯誤、批次耗時 p99、平均每批筆數；backlog 與建單速度、批次耗時與大小。
- **結算**：已結算活動、逾期未結算；以及最近建單批次的 Tempo trace 表格（點 Trace ID 開時間軸）。

**以實際秒殺驗證時發現的問題**：5,000 人搶 1,000 件後，「搶到名額」顯示 **0**。
- 原因：`flash_sale_purchases_total{outcome="accepted"}` 這個 label 在第一次 `inc()` 才建立。app 重啟後的第一場秒殺，
  Prometheus 抓到的第一個樣本已經是數百，`increase()` / `rate()` 沒有前一個樣本可比，整段搶購被算成 0。
- 秒殺正好是「部署後突然湧入、幾秒內結束」的流量，最容易踩到。一般 API 的計數器會持續累加，影響只有開頭一個抓取週期。
- 修正：啟動時把所有 outcome 建成 0（`metrics.py` 的 `FLASH_PURCHASE_OUTCOMES` / `FLASH_ORDER_OUTCOMES`，worker 的批次結果亦同）。
  測試檢查程式中用到的每個 outcome 都在清單內。重跑後顯示 1,069（實際 1,000；差異是 `increase()` 對時間範圍邊界的外插）。

其他觀察：
- 批次耗時直方圖的 bucket 較粗（0.25 / 0.5 / 1 / 2.5 秒），分位數是內插值：dashboard 顯示 p99 1.7 秒時，worker log 的實際最大值為 234 ms
  （高點來自 Docker 重啟後第一場、DB 快取冷的時候）。面板說明已註明，精確值看 worker log 或 Tempo。
- 這兩輪的端到端時間（搶到的人 p50 4.4–5.0 秒）比 §7.24 慢（1.8–3.1 秒），測試前 Docker 與所有容器剛重啟，
  PostgreSQL 與使用者快取都是冷的；原因見 §7.26（主要是使用者快取，不是 tracing）。

#### Watchdog（dead man's switch）

**問題**：Prometheus、Alertmanager 本身故障，或 Alertmanager 對外送不出通知時，所有告警都會靜默。
既有的 `AlertmanagerDown`、`AlertmanagerNotificationsFailing` 本身也要經過同一條路才送得出去。

**做法**：
- Prometheus 規則 `Watchdog`（`vector(1)`，永遠觸發）。
- Alertmanager 專用 route（最前面、不 continue，不進值班頻道）以 webhook 送到外部的 dead man's switch 服務（URL 在 Docker secret）。
- 外部服務超過時間沒收到 ping 就通知。`send_resolved: false`：Prometheus 停機後 Alertmanager 會送出 resolved，若送出會被誤當成存活訊號。
- 另加 `LogAlertsNotDelivered`：Loki ruler 的 log 告警走另一條路到 Alertmanager，Watchdog 涵蓋不到。

**實測**（本機 webhook 接收端代替外部服務）
- `group_interval` 與 `repeat_interval` 都設 1 分鐘時，ping 實際**每 2 分鐘**一次：重送只在 group_interval 的時間點檢查，
  距上次剛好差一點不到 1 分鐘就延到下一輪。`group_interval` 改 30 秒後約每 90 秒一次。
- 停掉 Prometheus（15:08:31）：ping 在 15:08:53、15:10:23、15:11:53 仍送出，之後完全停止，沒有送出 resolved。
  原因是 Alertmanager 保留最後收到的告警到其 `endsAt`（約 4 分鐘）。外部服務建議 Period 2 分鐘、Grace 5 分鐘，
  Prometheus 停機約 10 分鐘內會收到通知；Alertmanager 或主機停機時 ping 立即停止。
- secret 空白時：啟動 log 提示，Watchdog 只出現在 Alertmanager UI，不送任何地方（`amtool config routes test` 確認 Watchdog → `deadmansswitch`、
  其他告警路由不變）。

**已知限制**：需要一個外部服務（本環境網路無法連到 healthchecks.io，以本機接收端驗證機制）；
不涵蓋「Prometheus 正常但某個 exporter 停止」：那由各自的 `up == 0` 告警負責。

### 7.26 秒殺變慢的原因：tracing 還是快取？

§7.25 的秒殺比 §7.24 慢，當時有兩個嫌疑：Docker 重啟後快取冷、或 §7.24 之後開啟的 tracing。

**方法**（locust，loadtest 設定豁免限流）：每輪以 `TRACING_ENABLED=true/false` 重建 app1 / app2 / worker / expirer，
先跑 500 人搶 100 件的暖機場，再跑 5,000 人搶 1,000 件的正式場；開／關交替執行，記錄主庫與副本的 `xact_commit` 增量。

**第一組（未控制使用者快取）**：看起來 tracing 讓延遲翻倍。

| 輪次 | tracing | purchase p50 / p99 | 搶到的人 p50 | 主庫交易數 |
|---|---|---|---|---|
| off1 / off2 | 關 | 1.9 / 3.1 秒、1.6 / 2.7 秒 | 1.7 秒、1.9 秒 | — |
| on1 / on2 | 開 | 3.7 / 5.5 秒、3.7 / 5.2 秒 | 2.4 秒、2.3 秒 | — |
| off3 | 關 | 2.8 / 3.6 秒 | 2.0 秒 | +505 |
| on3 | 開 | 3.6 / 5.1 秒 | 2.4 秒 | **+3,193** |

主庫交易數差了約 2,700 筆，tracing 本身不會產生 SQL。pg_stat_statements 顯示多出來的幾乎都是
`get_current_user` 的 `SELECT users …`：使用者快取（快取 Redis，TTL 60 秒）未命中，回 DB 查使用者。
每輪正式場與上一輪相隔約 1 分鐘，剛好落在 TTL 邊緣，快取還有多少使用者取決於前一輪何時結束，
這組實驗的兩個 arm 快取狀態不同，結果不能歸因於 tracing。

**第二組（每輪正式場開始前刪除 5,000 位買家的使用者快取，兩邊都從冷快取開始）**：

| 輪次 | tracing | purchase p50 / p99 | 搶到的人 p50 | 主庫交易數 |
|---|---|---|---|---|
| on4 / on5 | 開 | 4.0 / 5.7 秒、4.1 / 5.9 秒 | 2.3 秒、2.4 秒 | +4,257、+4,756 |
| off4 / off5 | 關 | 3.5 / 5.1 秒、3.9 / 5.6 秒 | 2.2 秒、2.4 秒 | +4,245、+4,966 |

5,000 筆，全部 0 失敗、售出剛好 1,000。

**結論**：
- **主因是使用者快取**：同樣 tracing 關閉，快取熱時 purchase p50 1.6–1.9 秒，快取冷時 3.5–3.9 秒。
  冷快取時 5,000 位買家在 1–2 秒內各查一次 DB（認證讀主庫；副本只給能容忍落後的讀取），app CPU 滿載下排隊變長。
  §7.25 測試前 Docker 剛重啟，正是這個情況。
- **tracing 的影響約 5–15%**（purchase p50 4.0–4.1 對 3.5–3.9 秒），只有兩組樣本，與輪次間的變異（off1 與 off3 相差 0.9 秒）同量級，
  與 §7.24 一般流量的 −4% 吞吐一致。維持現行設定（取樣 10%）。
- 搶到的人的端到端時間兩邊相同（2.2–2.4 秒）：搶到的人多半在前段送出、當時佇列還短；worker 每批 50–110 ms，不是瓶頸。

**改善**：開賣前預熱登記關注買家的使用者快取，見 §7.27。

### 7.27 秒殺開賣前預熱使用者快取

**問題**（§7.26）：開賣瞬間 5,000 位買家同時第一次呼叫 API，使用者快取（TTL 60 秒）冷的話，每人各查一次主庫，
app CPU 滿載下搶購 p50 從 1.6–1.9 秒變成 3.5–3.9 秒。

**做法**：
- `POST /flash-sales/{id}/subscribe`：買家開賣前登記關注（開賣提醒），存在狀態 Redis 的 `fs:<id>:subs`（set）。
- order_expirer 每輪（30 秒）檢查開賣前 `FLASH_PREWARM_LEAD_SECONDS`（120 秒）內、尚未預熱的活動：
  SSCAN 登記名單，每 1,000 人一條 `SELECT … WHERE id IN (…) AND is_active`，以一個 pipeline 寫入快取 Redis 的 `user:<id>`，
  格式與認證回填的相同，`get_current_user` 讀到的就是一般的快取命中。完成後設 `fs:<id>:warmed`，每場只預熱一次；
  中途失敗不設標記，下一輪重來。
- 預熱的快取 TTL 保留到開賣後 `FLASH_PREWARM_HOLD_SECONDS`（300 秒）。預熱時段內才登記的人，登記當下直接把自己寫進快取。
- 預熱失敗只記錄並計數（`flash_sale_prewarm_runs_total{result="error"}`、告警 `FlashSalePrewarmFailing`），
  不讓逾時取消 / 結算這一輪失敗：預熱只影響效能，快取 Redis 故障時不該觸發 `OrderExpirerStalled`。
- 停用帳號的生效時間：預熱的買家最多延遲 LEAD + 掃描間隔 + HOLD ≈ 7.5 分鐘（一般使用者 60 秒），
  除非呼叫 `invalidate_user_cache`。這是本功能的取捨，可用兩個設定調整。

**驗證**（locust，loadtest 設定豁免限流）：每輪重建 app、跑 500 人暖機場，再建立 160 秒後開賣、5,000 人搶 1,000 件的正式場。
預熱組先讓 5,000 位買家登記，**兩組都在登記後清空這 5,000 人的使用者快取**（模擬很早以前登記、快取早已過期），
開賣前由 expirer 預熱（或沒有人可預熱）。

| 輪次 | 預熱 | purchase p50 / p99 | 沒搶到的人 p50 | 搶到的人 p50 / p99 | 開賣期間主庫交易數 |
|---|---|---|---|---|---|
| pw1 / pw3 / pw4 | 5,000 人，約 0.4 秒 | 2.3 / 3.8、2.6 / 3.6、1.9 / 3.6 秒 | 2.8–2.9 秒 | 2.7–3.1 / 3.8–4.1 秒 | **+8、+34、+34** |
| cold1 / cold2 / cold3 | 無 | 4.8 / 6.5、4.7 / 6.3、4.6 / 6.3 秒 | 4.9–5.1 秒 | 2.7–2.8 / 5.1–6.6 秒 | +4,788、+4,379、+4,434 |

6 輪全部 0 失敗、售出剛好 1,000。主庫 CPU 峰值 13–16%（冷快取 42–53%），PgBouncer 1%（冷快取 9–14%）。

- 搶購 p50 約減半、p99 6.3–6.5 → 3.6–3.8 秒；開賣期間的 DB 查詢從約 4,500 筆降到幾十筆（剩下的是建單）。
- 搶到的人 p50 兩邊相近：他們在最前面送出，當時佇列還短；p99 改善（5.1–6.6 → 3.8–4.1 秒）。
- 預熱本身：5,000 人 5 條 SELECT、約 400 ms，在開賣前 90–120 秒完成，不與搶購搶資源。
- 排除的一輪（pw2）：第一版腳本把活動設在 100 秒後開賣（已在預熱時段內），預熱在登記還沒送完時就執行（抓到 3,930 人），
  接著測試腳本清空快取把預熱結果刪掉，所以和冷快取一樣慢。這是測試步驟造成的（正式環境不會清快取，且預熱時段內登記的人會自行寫入快取），
  後續改成 160 秒後開賣，登記與清快取都在預熱時段之前完成。

**仍是瓶頸的部分**：預熱後 app CPU 峰值仍有 120–135%（每容器 2 個 worker），5,000 個請求在約 3.5 秒內處理完；
再往下要靠擴充 app 容器或減少每個請求的 CPU（JWT 驗證、JSON 序列化），不在本項範圍。

### 7.28 app CPU profiling

**目的**：秒殺開賣瞬間與 800 人混合流量時 app CPU 都已滿載（§7.27、§6.2），在決定「加容器」或「改程式」之前，先找出 CPU 花在哪裡。

**方法**（loadtest 設定豁免限流；app 映像不變）：
1. **py-spy**：以 sidecar 容器共用 app1 的 PID namespace（`--pid=container:docker-app1-1 --cap-add SYS_PTRACE`）取樣 uvicorn worker，
   800 人 Browse 混合流量（列表 10 : 詳情 8 : 搜尋 2 : 看購物車 4 : 加入購物車 1）。
2. **每請求 CPU**：單一端點壓測，app1 + app2 所有程序的 utime + stime 增量 ÷ 請求數（伺服器端實測，含 uvicorn / middleware）。
3. **in-process 分解**：在 app 容器內以 httpx `ASGITransport` 直接呼叫 FastAPI app（真實 DB / Redis），以 `time.process_time` 量測各步驟。
   （in-process 數字含 httpx client 本身的 CPU，只用來比較相對大小。）

**py-spy 的整體分布**（混合流量、忙碌樣本）：SQLAlchemy 32%、uvicorn HTTP / asyncio streams 13%、event loop 9%、FastAPI / Starlette 路由與 DI 7%、
asyncpg 6%、app 程式碼 4%、Pydantic / JSON 4%、metrics / tracing / logging 4%、Redis client 3%、JWT 3%。
SQLAlchemy 以 greenlet 執行，71% 的樣本看不到上層的 app 呼叫者，所以改用每請求 CPU 歸因到端點。

**每請求 CPU（伺服器端）**：

| 端點 | CPU / 請求 | 在 Browse 混合流量中的 CPU 占比 |
|---|---|---|
| `/health`（框架底線） | 0.22 ms | — |
| 商品列表（快取命中） | 0.56 ms | 8.5% |
| `/auth/me`（只有認證） | 0.57 ms | — |
| 商品詳情，熱門分布（多數命中快取） | 0.69 ms | — |
| 商品詳情，隨機 id（多數未命中） | 1.91 ms | 23% |
| 搜尋（不快取） | 2.28 ms | 7% |
| 加入購物車（寫入交易） | 4.80 ms | 7% |
| **`GET /cart/`**（壓測帳號平均 42 項） | **8.88 ms** | **54%** |

`GET /cart/` 依購物車大小（另建 1 / 3 / 10 / 42 項的測試帳號各 200 個）：3.46 / 3.51 / 4.19 / 5.50 ms。
**1 項就要 3.46 ms**，是 `/auth/me` 的 6 倍（認證相同），所以大部分是固定成本，不是品項數。

**`GET /cart/` 分解**（in-process CPU）：

| 步驟 | 1 項 | 42 項 |
|---|---|---|
| 開 session + `SELECT 1`（任何 DB 存取的固定成本） | 0.44 ms | — |
| **現行 `selectinload`（2 條 SQL：購物車列 → 商品 IN (…)）** | **1.58 ms** | **2.70 ms** |
| `joinedload`（1 條 SQL） | 0.91 ms | 1.56 ms |
| Core `select … join` 取 rows（1 條 SQL，不建 ORM 物件） | 0.79 ms | 1.06 ms |
| 回應序列化（FastAPI `serialize_response` + `jsonable_encoder` + `json.dumps`） | < 0.05 ms | **1.47 ms** |

認證本身不貴：`get_current_user` L1 命中 0.20 ms、未命中（Redis pipeline）0.51 ms；JWT 解碼 0.04 ms；Redis 一條指令 0.12 ms（breaker wrapper 幾乎沒有成本）。
秒殺端點也不貴（in-process）：搶購（Lua）1.37 ms、查結果 1.20 ms、活動狀態 0.80 ms，其中約 2/3 是每個已登入請求的固定成本。

**排除的懷疑**：
- py-spy 看到約 4% 的 `hmac.py` 直接掛在 event loop 下，先懷疑是 DB 連線反覆建立（每次 SCRAM 認證）。
  以 `/proc/net/tcp` 觀察：負載前後到 PgBouncer 都是固定 40 條（2 worker × 2 engine × 10）、沒有 TIME_WAIT，到 Redis 128 條固定，**沒有連線翻攪**。
  改用 blocking 取樣（完整 stack）後 hmac 只占 1.6%，nonblocking 取樣的 stack 不完整造成誤判。
- JWT（當時為 python-jose，7.41 改用 PyJWT）每次 42 µs，不是瓶頸。

**新發現（正確性）**：**購物車沒有品項數上限**。壓測帳號因反覆壓測累積到平均 42 項、最多 65 項，`GET /cart/` 的成本隨之上升；
任何帳號都可以把自己的購物車加到數千項，讓每次查看購物車都很貴。

**建議的修正（依效益排序；1–3 已實作，見 §7.29；4 見 §7.31）**：

| # | 修正 | 預估效果 |
|---|---|---|
| 1 | 購物車查詢改為 1 條 SQL（`joinedload` 或 Core select） | `GET /cart/` −0.7 ms（1 項）～ −1.6 ms（42 項） |
| 2 | 購物車回應直接 `model_dump_json()` 回傳，略過 FastAPI 的 `jsonable_encoder` | 42 項時 −1.4 ms |
| 3 | 購物車品項數上限（例如 100 種），超過回 400 | 封住最差情況；防濫用 |
| 4 | 商品詳情未命中、搜尋改用 Core 取 rows 直接產生 JSON | 詳情未命中 1.91 ms、搜尋 2.28 ms 的一部分 |
| 5 | 仍不夠時再加 app 容器（CPU-bound，PgBouncer 後 DB 連線不再是限制） | 約線性 |

預估 1 + 2 讓 `GET /cart/`（3 項）約 3.5 → 2.8 ms、（42 項）約 5.5 → 2.5–3 ms；在 Browse 混合流量中 app CPU 約省 10–20%（依購物車大小）。

### 7.29 購物車：1 條 SQL、直接序列化、品項上限

實作 §7.28 建議 1–3。

| 修正 | 檔案 | 內容 |
|---|---|---|
| 查詢改 1 條 SQL | `app/repositories/cart.py` | `selectinload`（2 條 SQL）→ `joinedload(CartItem.product, innerjoin=True)`，`ORDER BY cart_items.id` 不變 |
| 回應直接序列化 | `app/routers/cart.py` | `GET /cart/` 回傳 `Response(cart.model_dump_json())`，略過 FastAPI 的 `serialize_response` + `jsonable_encoder`；`response_model` 保留給 OpenAPI |
| 品項上限 | `app/config.py`、`app/repositories/cart.py`、`app/services/cart.py` | `CART_MAX_ITEMS`（預設 100）。超過回 `400 Cart cannot contain more than 100 different products`；已在車內的商品仍可累加 |

**品項上限的做法**：檢查併入原本的原子 upsert，不多一次來回：

```sql
INSERT INTO cart_items (user_id, product_id, quantity)
SELECT :user_id, :product_id, :quantity
WHERE (SELECT count(*) FROM cart_items WHERE user_id = :user_id) < :max_items
   OR EXISTS (SELECT 1 FROM cart_items WHERE user_id = :user_id AND product_id = :product_id)
ON CONFLICT (user_id, product_id)
DO UPDATE SET quantity = cart_items.quantity + excluded.quantity, updated_at = now()
RETURNING cart_items.*
```

沒有回傳列表示被上限擋下。`count(*)` 走 `_user_product_cart_uc` 的 Index Only Scan（0 heap fetches），未達上限時 `EXISTS` 不會執行。
這是**軟上限**：同一使用者並發新增不同商品時，各自的 `count(*)` 看不到彼此未 commit 的列，最多超出「同時請求數」。
目的是封住「購物車數千項」的最差情況，不需要嚴格到要鎖使用者列。

**過程中的發現：SQLAlchemy 無法快取 `ON CONFLICT` 敘述**。

| 版本 | CPU / 加入購物車請求 |
|---|---|
| 舊（無上限，`insert().on_conflict_do_update()`） | 5.22–5.50 ms |
| 第 1 版：先另查 `count(*)` 再 upsert | 6.05–6.33 ms（多一次來回） |
| 第 2 版：SQLAlchemy `insert().from_select()` + 子查詢 + `on_conflict_do_update()` | 6.95–7.10 ms |
| **最終：`text()` + `select(CartItem).from_statement()`** | **3.11–3.42 ms** |

第 2 版比第 1 版更慢。原因是 PostgreSQL dialect 的 `on_conflict_do_update()` 沒有 cache key（`NO_CACHE_KEY`），
**每次執行都重新編譯 SQL**。in-process 量測：同一敘述 SQLAlchemy 版編譯 + 執行 1.47 ms（含子查詢 2.44 ms），`text()` 版 0.44 ms，320 次中 319 次命中 compiled cache。
舊版本來也每次都在重編 upsert，所以最終版加上限後反而比舊版快約 38%。
（其他可能也無法快取的敘述見 §7.30 的全面掃描。）

**回應相容性**：新舊映像對空購物車（34 B）、1 項（406 B）、42 項（15,637 B）的 `GET /cart/` 回應 **逐位元組相同**，
`content-type: application/json`，Decimal 仍是字串。

**A/B（舊 = 上一個 commit 的映像，新 = 本次；loadtest 設定豁免限流；各 2 輪以上）**：

| 情境 | 舊 | 新 | 差異 |
|---|---|---|---|
| `GET /cart/`，1 項：CPU / 請求 | 3.42–3.48 ms | 2.54–2.78 ms | −20～−26% |
| 　同上：rps（200 人） | 836–843 | 1,010–1,080 | +20～+28% |
| `GET /cart/`，42 項：CPU / 請求 | 5.19–5.71 ms | 3.97–4.18 ms | −23～−27% |
| 　同上：rps | 520–567 | 669–705 | +24～+29% |
| 加入購物車（空車開始）：CPU / 請求 | 5.22–5.50 ms | 3.11–3.42 ms | 約 −38% |
| 　同上：rps | 476–503 | 704–784 | +45～+55% |
| Browse 800 人：app CPU（滿載 400%） | 140–143% | 128–131% | −9% |
| 　同上：整體 p99 | 290–390 ms | 270–280 ms | |
| 　同上：`/cart/` p99 | 440–600 ms | 370–440 ms | |

Browse 混合流量兩邊都是約 770 rps（未飽和，由 locust 使用者數決定），所以省下的是 CPU 餘裕與尾端延遲。
加入購物車壓測中，新版有 371–591 個 400：locust 使用者集中在少數 token，這些帳號在 5 秒內加到 100 種上限，屬預期行為（舊版同情境下單一購物車長到 142–175 項）。

**E2E 驗證**：
- 加入 → 累加 → 超過庫存 400（交易回滾，數量不變）。
- 加到 100 種 → 第 101 種 400、品項數維持 100。
- 上限時累加既有商品 200。
- 移除 1 項後可再加入新商品。

測試：351 passed（新增敘述可快取、上限回 None → 400、購物車只用 1 條 JOIN 的單元測試）。

### 7.30 SQL 編譯快取全面掃描

**目的**：§7.29 發現 SQLAlchemy 無法快取 `ON CONFLICT` 敘述而每次重新編譯（約 1 ms CPU）。找出其他同類敘述。

**方法**：
- 在 app 容器內以全域 `after_cursor_execute` 事件監聽 `Engine`，對每次執行記錄 `ExecutionContext` 的快取狀態（`cached since` / `generated in` / `no key`）。
- 以 httpx `ASGITransport` 直接驅動 FastAPI app（真實 DB / Redis），涵蓋所有端點：
  - 註冊、登入、refresh、`/auth/me`、登出；
  - 商品列表（cursor / skip / 搜尋 / 分類）、詳情、404、建立、修改、下架；
  - 購物車新增、累加、修改、刪除、清空；
  - 結帳（含 Idempotency-Key 重送）、查詢、付款、取消、賣家改狀態、賣家訂單；
  - 秒殺建立、關注、搶購、查結果；
  - 背景工作：worker 批次、預熱、逾時取消、結算。
- 同一流程跑 3 輪（商品快取關閉、每輪清除使用者快取以走 DB 路徑），第 2–3 輪仍不是 cache hit 的就是問題敘述。
  - 為了讓本程序處理秒殺 stream 與逾時訂單，掃描時暫停 order_expirer、flash_sale_worker 容器。

**結果**：60 種敘述、405 次執行中，只有庫存的批次 UPDATE 無法快取：

| 敘述 | 使用處 | 狀態 |
|---|---|---|
| `UPDATE products … FROM (VALUES (…), (…)) AS v WHERE … RETURNING` | 結帳扣庫存（`decrease_stock_bulk`） | `NO_KEY`，且每種品項數都是不同的 SQL |
| `UPDATE products … FROM (VALUES …) AS v` | 取消訂單歸還庫存（`increase_stock_bulk`） | `NO_KEY` |

原因：`values(...).data(rows)` 把資料列嵌入敘述結構，無法產生 cache key。其他敘述（含 §7.29 改寫後的購物車 upsert、秒殺 worker 的批次敘述）第 2 輪起都是 cache hit。

**修正**：
- 改為 `FROM unnest(:ids::int[], :qtys::int[]) AS v(id, qty)`，以模組層級敘述加上陣列參數執行。
  - 不論幾項都是同一條已快取的 SQL。
  - PostgreSQL 計畫仍是 Nested Loop + `products_pkey` Index Scan（unnest 預估 100 列也不會改成全表掃描）。
- 順帶：逾時取消 job 原本「依序鎖定商品後，每個商品一條 UPDATE」，改為共用 `increase_stock_bulk`（同樣依 id 排序鎖定，再一條 UPDATE），N 次來回 → 1 次。

| 量測 | VALUES（舊） | unnest（新） |
|---|---|---|
| in-process，每次執行 CPU，1 / 3 / 10 項 | 1.11 / 1.52 / 1.49 ms | 0.46 / 0.61 / 0.50 ms |
| 下單壓測（加 3 項 + 結帳，100 人，loadtest 設定，2 輪）：CPU / 訂單 | 15.79–16.89 ms | 15.08–15.75 ms |
| 　同上：訂單 rps | 141–150 | 148–156 |
| 　同上：訂單 p99 | 420–450 ms | 390–400 ms |

約 −5% CPU / 訂單，與 in-process 每次省 0.6–1 ms 一致。
結帳本身的大部分 CPU 在 3 次加入購物車與 ORM（訂單、明細、checkout 建立），不在這條敘述（後者見 §7.32）。

修正後重新掃描：59 種敘述第 2–3 輪 **全部 cache hit**。測試：352 passed（新增：兩條庫存敘述可快取、參數為排序後的陣列、逾時取消只用一條 UPDATE 歸還）。

> 掃描腳本不在 repo 內（會建立測試帳號、商品與訂單，只適合壓測環境）。新增 SQL 時的原則：
> 不要用 `values().data()`、PostgreSQL `insert().on_conflict_*()`（改用 `text()` + `from_statement`），
> 並在單元測試中斷言 `stmt._generate_cache_key() is not None`。

### 7.31 商品詳情 / 列表 / 搜尋：Core 取 rows 直接產生 JSON

實作 §7.28 建議 4。兩個端點原本就直接回傳序列化好的 bytes（沒有經過 FastAPI 的 `jsonable_encoder`），剩下的成本是：
AsyncSession、ORM 物件建立、Pydantic 驗證、每次請求重新組 SQL 表達式。

**in-process 比較**（真實 DB，每次 CPU）：

| 方式 | 詳情（未命中快取） | 搜尋（20 筆） |
|---|---|---|
| 原本：ORM + `Product.model_validate` / `TypeAdapter.dump_json` | 0.61 ms | 0.85 ms |
| Core 取 rows + `pydantic_core.to_json`，經 session | 0.40 ms | 0.52 ms（預建敘述） |
| **Core 取 rows + `to_json`，直接用連線（不建 session）** | **0.30 ms** | **0.31 ms** |
| PostgreSQL `json_build_object` 產生 JSON | 0.39 ms | — |

PostgreSQL 產生 JSON 沒有比較快，且輸出格式不同（`"name" : "x"` 有空白），不採用。

**修正**：

| 項目 | 檔案 | 內容 |
|---|---|---|
| JSON 產生 | `app/schemas/product.py` | `PRODUCT_FIELDS = tuple(Product.model_fields)`；`product_json(row)` / `products_json(rows)` 以 `pydantic_core.to_json` 序列化 |
| 查詢 | `app/repositories/product.py` | `get_active_row` / `list_active_rows`：只取公開欄位（順序同 schema）。詳情敘述預先建立；列表 / 搜尋依條件組合（cursor / 分類 / 搜尋 / skip）預建最多 16 種，值一律是 bind 參數。原本的 ORM `get_active_products` 移除 |
| 連線 | `app/database.py`、`app/db_replica.py` | 新增 `read_connection()`；`replica_read` 改為交給 fn `AsyncConnection`（只有商品列表 / 搜尋使用） |
| 詳情路由 | `app/routers/products.py` | 移除 `Depends(get_read_db)`：只在快取未命中時取連線，**快取命中不再建立 session** |

略過 Pydantic 回應驗證是安全的：欄位的正確性由 DB 約束保證（NOT NULL、`price > 0`、`stock >= 0`）。

**回應相容性**（快取清空後新舊映像各抓一次，全部是 DB 路徑）：
- 詳情 7 個商品 + 1 個 404：**逐位元組相同**。
- 列表 / 搜尋：**JSON 內容相同**，只有欄位順序改變。原本以 `TypeAdapter` 序列化 ORM 物件時，欄位順序是 ORM 物件屬性的順序（`name, stock_quantity, is_active, …`），現在與詳情一致，依 schema 順序。
- 空結果逐位元組相同；狀態碼、`X-Next-Cursor`、`Link`、content-type 都相同。

**A/B（舊 = 上一個 commit 的映像；loadtest 設定豁免限流；每輪前清空商品快取；2 輪）**：

| 端點 | 舊 CPU / 請求 | 新 CPU / 請求 | 差異 | rps（舊 → 新） |
|---|---|---|---|---|
| 商品詳情，隨機 id（多數未命中） | 1.46–1.47 ms | 0.86–0.89 ms | **−40%** | 1,752 → 2,443–2,555 |
| 商品詳情，熱門分布（多數命中） | 0.59–0.62 ms | 0.45–0.46 ms | −25%（命中不再建 session） | 3,528–3,721 → 4,247–4,289 |
| 搜尋 | 1.94–2.08 ms | 1.35–1.44 ms | **−30%** | 1,196–1,290 → 1,527–1,568 |
| 列表（多數命中快取） | 0.41–0.45 ms | 0.39–0.45 ms | 持平 | 持平 |
| Browse 800 人：app CPU（滿載 400%） | 118–119% | 98–103% | −15% | 約 778（未飽和） |
| 　同上：p99 | 140–150 ms | 110–120 ms | | |

（Browse 的 app CPU 與 §7.29 不是同一輪量測，不直接比較；以本節同輪的新舊 A/B 為準。）
商品詳情熱門分布的少量失敗是已下架商品的 404，新舊版相同。

測試：372 passed。
- 新增：Core JSON 與 schema 序列化逐位元組相同（含中文、引號、換行、`0.10`）；
- 新增：16 種列表敘述都可快取、搜尋保留 `id + 0` 排序、值都是 bind 參數；
- 新增：詳情只取上架商品；
- 路由測試改為 mock rows。

### 7.32 結帳：Core 取出 / 鎖定 / 扣庫存，checkout + 訂單 + 明細一條 SQL

§7.30 的結論：下單的 CPU 大部分在 ORM 建立訂單（checkout、orders、order_items 的 unit of work），不在扣庫存那條 SQL。

**修正前的分解**（in-process，真實 DB，每輪在交易內執行後 rollback）：

| 步驟 | 1 項 | 3 項 |
|---|---|---|
| 取出購物車 `DELETE … USING products … RETURNING`（ORM bulk delete，經 session） | 0.75 ms | 0.77 ms |
| 鎖定商品 `SELECT … FOR UPDATE`（ORM 查詢 + `populate_existing`） | 0.69 ms | 0.79 ms |
| 扣庫存 `UPDATE … FROM unnest(…)`（經 session） | 0.61 ms | 0.64 ms |
| 建立 checkout / 訂單 / 明細（ORM flush，3 條 INSERT） | 約 2.3 ms | 約 2.6 ms |
| **service 合計**（`create_order_from_cart`） | **4.38 ms** | **4.85 ms** |
| 回應：`serialize_response` + `jsonable_encoder` + `json.dumps` | 0.29 ms | 0.40 ms |

**修正**：

| 項目 | 檔案 | 內容 |
|---|---|---|
| 取出購物車 | `app/repositories/cart.py` | 模組層級 Core `DELETE`，在 session 的連線上執行（同一筆交易） |
| 鎖定商品 | `app/repositories/product.py` | Core 取公開欄位 `FOR UPDATE`（`expanding` bind，可快取），建成 transient `Product`（不加入 session）。可購買判斷仍是 `Product.unavailable_reason`，回應直接用這些物件 |
| 扣 / 還庫存 | 同上 | `decrease_stock_bulk`、`increase_stock_bulk` 改在連線上執行（取消訂單、逾時取消也受惠） |
| 建立訂單 | `app/repositories/order.py` | `_CREATE_CHECKOUT_SQL`：一條 data-modifying CTE 依序 INSERT checkouts → orders → order_items，陣列參數（unnest），明細以 `JOIN o USING (seller_id)` 對到自己賣家的訂單；直接由 RETURNING 組出 `Checkout` schema |
| 回應 | `app/routers/orders.py` | `Response(checkout.model_dump_json())`，略過 FastAPI 回應驗證與 `jsonable_encoder`；Idempotency-Key 重送查到的 ORM 物件在這裡轉成 schema |

SQL：6 條 → **4 條**（DB 來回少 2 次）。不論幾個賣家、幾項商品都是同一組已快取的敘述。

**修正後的分解**（同一支腳本）：

| 步驟 | 1 項 | 3 項 |
|---|---|---|
| 取出購物車 | 0.33 ms | 0.34 ms |
| 鎖定商品 | 0.42 ms | 0.49 ms |
| 扣庫存 | 0.35 ms | 0.37 ms |
| **service 合計** | **1.66 ms（−62%）** | **1.82 ms（−62%）** |

**正確性**（真實 DB，交易內驗證後 rollback）：
- 購物車含 3 個賣家的 4 項商品，外加 1 項下架商品：
  - 拆成 3 筆訂單，各自的金額正確；
  - 庫存扣減正確，回應中的庫存是扣減後的值；
  - 下架商品留在購物車；
  - 狀態是 `PENDING / PENDING`。
- 回應與 `GET /orders/checkouts/{id}` 的 ORM 讀回結果**逐位元組相同**，也與舊路由（`response_model` + `JSONResponse`）**逐位元組相同**。測試資料含中文、引號、換行、`0.10`。
- 同一個 Idempotency-Key 再結帳：CTE 撞到 `uq_checkouts_buyer_idempotency_key`，拋出 `IntegrityError`，與 ORM 版相同（`place_order` 會 rollback 後回傳先前的結帳）。
- HTTP 端對端（經 nginx）：新建、重送（`Idempotent-Replayed: true`）、`GET /checkouts/{id}` 三者內容相同；空購物車 400、取消 200。

**A/B**（加 3 項 + 結帳，100 人，loadtest 設定，舊 = 上一個 commit 的映像；4 輪，新舊交錯、後兩輪順序對調）：

| 量測 | 舊 | 新 |
|---|---|---|
| CPU / 訂單（含 3 次加入購物車） | 19.1–23.1 ms | **14.7–15.9 ms（約 −28%）** |
| 訂單 rps | 103–125 | **139–151** |
| 訂單 p50 | 230–270 ms | 180 ms |
| 訂單 p99 | 450–690 ms | 340–550 ms |

- 舊版本輪的 CPU / 訂單比 §7.30 量到的 15–16 ms 高：DB 中累積了較多未付款訂單，各輪的環境不同。所以只比較同一輪的新舊。
- 伺服器端每筆省下的 CPU（約 5–7 ms）大於 in-process 的差距（service 約 2.7 ms + 回應約 0.3 ms）。推測是並發時 ORM 物件造成的 GC 與 greenlet 切換成本，未進一步驗證。

測試：379 passed。新增 `tests/test_order_core.py`：
- 一條 SQL、陣列參數、enum label；
- 依訂單分組組出 schema、付款期限、回應中的庫存；
- 列數不符時拋錯；
- 回應與舊路由逐位元組相同；
- transient 商品可套用可購買判斷；
- 新敘述都可快取。

既有測試改為 mock session 的連線（`db.connection()`）。

### 7.33 加入購物車 / 改數量：Core 查商品與寫入、直接序列化

§7.32 之後，下單路徑剩下最大的成本是每次結帳前的 3 次 `POST /cart/items`。

**修正前**：
- 伺服器端每請求 CPU 3.02 ms。
- in-process 的 service 部分約 1.2 ms：
  - 查商品 `product_repo.get`（ORM，經 session）0.65 ms；
  - upsert（`select(CartItem).from_statement(text)`，經 session）0.59 ms。
- 其餘是認證、session、commit 與框架的固定成本（`/auth/me` 是 0.57 ms）。

**修正**：

| 項目 | 檔案 | 內容 |
|---|---|---|
| 查商品 | `app/repositories/product.py` | `get_snapshot`：模組層級 Core 敘述（依 id，不過濾上架狀態），在 session 的連線上執行，建成 transient `Product`。可購買判斷仍是 `Product.is_purchasable` / `can_fulfill` |
| upsert | `app/repositories/cart.py` | 同一條 `_ADD_QUANTITY_SQL`（`RETURNING id, user_id, product_id, quantity`），改在連線上執行，回傳 Core row |
| 改數量 | 同上 | `_SET_QUANTITY_STMT`：模組層級 Core `UPDATE … RETURNING` |
| 回應 | `app/routers/cart.py` | `POST` / `PUT /cart/items` 與 `GET /cart/` 相同，直接 `model_dump_json()` 回傳 |

> 踩到的坑：`update()` 的 bind 參數不能與欄位同名（`user_id`、`product_id`、`quantity`）。
> SET 子句會自動使用欄位名稱的參數，SQLAlchemy 在**帶參數執行時**才拋 `CompileError`；只呼叫 `stmt.compile()` 的單元測試不會發現。
> 這個錯誤由端對端比對抓到（`PUT` 回 500），已改為 `b_` 前綴，測試改以 `compile(column_keys=…)` 依實際參數編譯。

**in-process**：查商品 0.65 → 0.44 ms，upsert 0.59 → 0.43 ms。

**回應相容性**（經 nginx，新舊映像各跑一次同一組情境）：
- 12 個情境的狀態碼與 body 都相同：
  - 新增、累加；
  - 下架、不存在（404）；
  - 單次超過庫存、累計超過庫存（400）；
  - 數量 0（422）；
  - 改數量成功、超過庫存、不在購物車（404）；
  - 購物車列表。
- 唯一的差異是重跑時新建列的 id。
- 單元測試另外確認：直接序列化與 `response_model` + `JSONResponse` 的輸出逐位元組相同（含中文、引號、換行、`0.10`）。

**A/B**（舊 = 上一個 commit 的映像；loadtest 設定）：
- 加入購物車：200 人、2,000 個帳號，每輪前清空購物車，壓測時品項上限調為 1,000；4 輪，新舊交錯、後兩輪順序對調。
- 下單：加 3 項 + 結帳，100 人；2 輪，順序對調。

| 量測 | 舊 | 新 |
|---|---|---|
| 加入購物車：CPU / 請求 | 2.89–3.00 ms | **2.48–2.55 ms（約 −14%）** |
| 　同上：rps | 758–785 | 833–868 |
| 下單（含 3 次加入購物車）：CPU / 訂單 | 14.32–14.54 ms | **12.64–12.99 ms（約 −11%）** |
| 　同上：訂單 rps | 152–153 | 163 |

- 加入購物車壓測時，app CPU 只有約 215%（滿載 400%），p50 卻約 200 ms。原因是整台機器的 CPU 已接近滿載：測試機只有 4 核，壓測時 PostgreSQL 約 100%、app1 + app2 約 190%，PgBouncer、nginx、副本合計約 40%。
  上線環境 DB 與 app 分開部署時不會互搶。
- 本輪下單的舊版數字（14.3–14.5 ms）比 §7.32 量到的新版（14.7–15.9 ms）略低：各輪的 DB 狀態不同，只比較同一輪的新舊。

測試：381 passed。新增：
- 寫入敘述都可快取；
- `get_snapshot` 回傳 transient 商品（含下架）或 None；
- 改數量以實際參數編譯；
- 回應與 `response_model` 路徑逐位元組相同。

### 7.34 狀態 Redis 高可用（Sentinel）

**問題**：狀態 Redis 只有一台。它停止時，所有已登入請求（黑名單 fail-closed）、登出、refresh、秒殺都回 503，直到有人處理。

**架構**：1 主 2 副本 + 3 個 Sentinel（quorum 2、`down-after` 5 秒）；`min-replicas-to-write 1`；登出 / refresh 的寫入加 `WAIT 1`。
app 在 `app/redis_sentinel.py` 向 Sentinel 詢問主節點；未設定 `REDIS_SENTINELS` 時維持單機連線。

**測試方法**：持續約 380 req/s（`/auth/me`、登出、refresh、秒殺、商品列表），第 8 秒讓主節點故障。結束後**逐筆核對已回成功的寫入**：
已登出的 token、用過的 refresh token 再用一次必須是 401；每個 202 的搶購必須有訂單。

最終版本：

| 情境 | 錯誤期間 | 遺失（登出 / refresh / 秒殺） |
|---|---|---|
| `docker kill` | 7.0 秒 | 0 / 0 / 0 |
| 卡住 6.3 秒後恢復（最壞時間點，3 次） | 7.6–7.7 秒 | 0 / 0 / 0 |
| 計畫性切換（`planned-failover.sh`，正式版 1 次） | 1.8–2.4 秒 | 0 / 0 / 0 |

另外兩個情境在較早的版本測得，最終修正後沒有重跑：卡住且不恢復 7.1 秒、`docker stop` 7.8 秒，都是零遺失。
商品列表在所有情境都沒有錯誤，秒殺沒有超賣或重複訂單。

中斷時間的組成：約 5 秒確認故障（`down-after`）、約 1 秒選出並升級新主節點、約 1 秒等副本改接與 breaker 探測。
調低 `down-after` 可以縮短，代價是短暫的網路抖動也會觸發切換。

**測試過程找到的問題**（只看「有沒有恢復」不會發現，要逐筆核對）：

| 問題 | 實測影響 | 修正 |
|---|---|---|
| `SENTINEL FAILOVER` 不會先停舊主節點的寫入。`WAIT 1` 也擋不住：確認的可能是另一個稍後會被重新同步的副本 | 遺失 102 筆登出、47 筆 refresh；錯誤 10 秒 | `planned-failover.sh`：暫停寫入 → 副本追上 → 切換 → 立即降級舊主節點 |
| 主節點卡住又恢復：閒置連線沒有斷，直接沿用、寫進已被取代的主節點 | 遺失 19 筆登出、10 筆 refresh、2 筆秒殺 | 任何連線失敗後，閒置連線下次使用前重新詢問 Sentinel |
| 舊主節點回 `NOREPLICAS` 時連線沒有更換 | 寫入錯誤持續 16 秒 | 收到 `NOREPLICAS` 就更換連線（不計入 breaker，讀取不受影響） |
| 切換期間各 Sentinel 的答案不一致，redis-py 採用第一個回答的 | 上面兩項修正後仍遺失 11–34 筆登出 | 同時詢問全部；有人正在切換、其他人仍回報同一台時視為沒有主節點，否則採用 epoch 最新的 |
| 副本全量同步預設先等 5 秒 | 切換後只有 1 個可用副本的時間變長 | `repl-diskless-sync-delay 0` |

**成本**：登出多 `WAIT` 後 p50 0.15–0.18 → 0.20–0.32 ms；讀取路徑沒有額外成本；詢問 Sentinel 0.8 ms，只發生在建立新連線時。
每個 Redis 節點約 13 MB、Sentinel 約 4 MB。

**限制**

- Redis 複寫是非同步的，以上「零遺失」是實測結果，不是保證。秒殺與限流沒有 `WAIT`：主節點在複寫前瞬間毀損時，可能有買家收到 202 但沒有訂單。
- 網路分割時，若 app 與舊主節點在同一側，舊主節點在失去副本後最多 10 秒（`min-replicas-max-lag`）仍會收寫入；登出有 `WAIT`，會回 503。
- 主 compose 的節點都在同一台主機。跨主機部署用 `docker-compose.redis-node.yml`；本次以一台機器上的 3 組節點（host network、不同 loopback 位址）驗證計畫性切換、整組停止與歸隊，**沒有在 3 台實體主機上測試**。

**測試**（`tests/test_redis_sentinel.py`）：以假的 Sentinel / Redis TCP server 驗證 failover 後重連、READONLY、NOREPLICAS、過期連線、
各 Sentinel 答案不一致、Sentinel 沒有回應，以及 `WAIT` 與 `SET` 在同一條連線且不在 MULTI 內。

### 7.35 PostgreSQL 主庫自動切換（Patroni）

**問題**：主庫故障時副本不會自動升級，寫入中斷到有人手動處理為止。

**作法**：3 個 PostgreSQL 節點由 Patroni 管理、3 個 etcd 記錄誰是主庫，HAProxy 每秒詢問各節點的角色並導流，PgBouncer 改連 HAProxy。
同步複寫（`synchronous_mode: quorum`）：任一副本落盤後才回覆 commit 成功，且只有確認完整的副本能升為主庫。操作說明見 README「PostgreSQL 高可用」。

**故障測試**：4 核心單機，持續約 60–100 單/秒加上讀取，結束後逐筆核對 DB。下單失敗時以同一個 `Idempotency-Key` 重試。

| 情境 | 下單中斷 | 商品列表 | 回成功的訂單數 | 遺失 / 重複 / 庫存差異 |
|---|---|---|---|---|
| 計畫性切換（app 修正前） | 2.3 秒 | 3 個錯誤 | 1,762 | 0 / 0 / 0 |
| `docker kill` 主庫（app 修正前） | 20.8 秒 | **中斷 18.2 秒** | 2,424 | 0 / 0 / 0 |
| `docker kill` 主庫 | 22.1 秒 | 無錯誤，開頭 4.9 秒沒有回應 | 1,750 | 0 / 0 / 0 |
| 主庫卡住 24 秒後恢復 | 21.9 秒 | 無錯誤 | 1,536 | 0 / 0 / 0 |
| `docker stop` 主庫 | 4.2 秒 | 無錯誤 | 1,232 | 0 / 0 / 0 |
| 秒殺進行中 `docker kill` 主庫 | 20.3 秒 | 無錯誤 | 1,244（秒殺） | 0 / 0 / 未超賣 |

單一連線連續寫入的測試：

| 情境 | 結果 |
|---|---|
| PostgreSQL 主程序 `kill -9`（Patroni 還在） | 最長間隔 2.1 秒 |
| 1 個 etcd 停止 / 3 個全停 28 秒 | 0 失敗，無停頓 |
| 1 個副本停止 | 0 失敗，無停頓 |
| 2 個副本都停止 | 卡 3.3 秒後改為非同步，0 失敗 |
| 3 組節點模擬 3 台主機，主庫與 etcd 一起停止（3 次） | 19–26 秒恢復，資料完整 |

主庫突然消失時的 21–22 秒幾乎都是 `ttl`：主庫失聯 20 秒後才會選新主庫，而 20 秒是 Patroni 允許的最小值。

**過程中找到的問題**

| 問題 | 影響 | 修正 |
|---|---|---|
| 切換期間 app 回 500 | client 無法分辨是程式錯誤還是可以重試 | `app/db_errors.py` 分類，回 503 + `Retry-After` |
| 主庫中斷時副本也被判為不可用（不再串流） | 副本明明活著，商品列表仍中斷 18.2 秒 | 主庫查不到時改由副本回應；主庫失敗後 1 秒內不再等它 |
| PgBouncer 登入失敗後預設等 15 秒才重試 | 新主庫就緒後仍要多等 | `server_login_retry = 1`、`query_wait_timeout` 10 → 5 秒 |
| 建立副本時等待主庫的慢速 checkpoint | 全新安裝的副本遲遲無法就緒 | `basebackup: checkpoint: fast`，全新安裝 14 秒、重建副本 4 秒 |
| 新叢集剛建立幾秒就停掉主庫，沒有切換 | 寫入中斷到舊主庫恢復 | 不修：當時沒有任何副本被確認是完整的，切換可能遺失資料 |

**成本**：同步複寫開 / 關交替各測 2 次。單一併發下單 p50 19.5、18.9 ms（開）對 18.7、17.8 ms（關），約多 1 ms；
8 併發 138、152 單/秒（開）對 148、149（關），差異在雜訊內。這是同一台主機的數字，跨主機時每次 commit 會多一次網路來回。
閒置時記憶體：副本各約 170 MB、etcd 各約 36 MB、HAProxy 約 9 MB。

**限制**

- 主 compose 的節點都在同一台主機；跨主機部署用 `docker-compose.postgres-node.yml`，**沒有在 3 台實體主機上測試**，也沒有測試網路分割。
- HAProxy 與 PgBouncer 仍是單點（已於 §7.37 處理）。
- 兩個副本都不在時退回非同步，此時主庫毀損會遺失資料。選擇可用性優先；若寧可停止寫入，設 `synchronous_mode_strict: true`。
- 自動切換不能取代備份（見 7.36）。

### 7.36 PostgreSQL 備份與還原演練

**問題**：自動切換擋不住誤刪、程式錯誤與主機全毀，而專案沒有任何備份。

**作法**：pgBackRest 連續歸檔 WAL + 每日備份，加密後存本機並可另存 S3；獨立容器每 7 天自動還原一次並檢查資料。操作見 README「PostgreSQL 備份與還原」。

**還原測試**

| 情境 | 結果 | 時間 |
|---|---|---|
| 正式資料（454 MB，22 萬筆訂單）還原到最新 | 8 張資料表逐列雜湊全部相同 | 3.6 秒 |
| 誤刪整張資料表後還原到刪除前 | 20 筆全部救回，不含刪除後的寫入；正式庫不受影響 | 3.6 秒（小型測試庫） |
| 持續寫入時 `docker kill` 主庫，再從備份還原 | 回成功的 72 筆全部都在，與正式庫無差異 | — |
| 資料庫、etcd、本機備份全部刪除，只剩 S3 | 重建出 1 主 2 副本，資料完整 | 30 秒（小型測試庫） |
| S3 斷線時繼續寫入 | 本機備份庫約 2 分鐘內收到全部 WAL；S3 恢復後自動補齊 | — |
| 3 組節點模擬 3 台主機（只存 S3），主庫與 etcd 停止 | 新主庫自動接手備份 | — |

還原時間與資料量成正比；資料量增加後，以 `pg_restore_drill` 每週記錄的實測時間為準。

**成本**（4 核心單機，454 MB）：第一次完整備份 9.1 秒，之後 2.1–2.6 秒，壓縮後 82 MB。
備份期間下單 168、168 單/秒，平常 140、161 單/秒：沒有可測得的影響，但備份只有兩三秒，資料量大時需重新量測。
滾動升級期間連續寫入 0 失敗，切換主庫時停頓 2.1 秒。

**過程中找到的問題**（只看「備份成功」不會發現）

| 問題 | 影響 | 修正 |
|---|---|---|
| 本機備份庫是空的、只剩 S3 時，pgBackRest 自動選擇備份庫會到錯的地方讀檔 | **主機全毀時無法還原** | `restore.py` 明確選出有可用備份的備份庫 |
| S3 故障時，排程等所有備份庫都就緒才開始 | 本機備份也跟著停 | 各備份庫獨立判斷 |
| 同步歸檔會卡在送不進 S3 的那一段 WAL | 之後的 WAL 都進不了本機備份庫 | `archive-async`、`io-timeout=10` |
| 以份數保留完整備份 | 手動多跑兩次備份，可還原範圍就從兩週縮成幾分鐘 | 改以天數保留 |
| 同步複寫等正式設定會一起還原出來 | 獨立還原的資料庫寫入會卡住（等不存在的副本） | 啟動時覆寫 |

**限制**：S3 以模擬器（moto + nginx TLS）測試，沒有對真實的 AWS S3 測試。
上表以 pgBackRest 2.54.2 測得；Dockerfile 實際安裝的是 2.60.2，已用它重跑時間點還原、只剩 S3 的叢集重建（25 秒）與正式資料的還原演練，結果相同。

### 7.37 HAProxy 與 PgBouncer 的單點

§7.35 之後資料庫能自動切換，但 app 到資料庫之間的 PgBouncer 與 HAProxy 各只有一個，任一個停止或卡住就全部中斷。

**做法**：兩條獨立的路徑（`pgbouncer → haproxy`、`pgbouncer2 → haproxy2`），由 app 選路（`app/db_endpoints.py`），不加 VIP 或另一層 proxy：
多一層 proxy 又是新的單點，而 VIP（keepalived）只能發現主機或行程消失，不容易發現「還在但卡住」。

- 每個 process 每 0.5 秒對每條路徑走完整條執行 `SELECT 1`；連續兩次失敗且另一條正常時，中斷該路徑的連線並改走另一條。
- 兩條都失敗代表資料庫本身在切換，不動作。
- 取用連線時檢查是否已斷線（不需網路來回）；恢復後每 0.5 秒最多移回一條連線。

**結果**（約 300 個請求/秒，下單全部買同一個商品，逐筆核對訂單與庫存）

| 故障 | 503 數 | 503 發生期間 | 最長沒有下單成功 | 遺失 / 重複 / 庫存差異 |
|---|---|---|---|---|
| 對照：單一路徑，PgBouncer 卡住 12 秒 | 1（另有 1 個 500） | — | 12.1 秒（= 卡住多久就停多久） | 0 / 0 / 0 |
| PgBouncer 卡住 | 8 | 0.1 秒 | 5.0 秒 | 0 / 0 / 0 |
| HAProxy 卡住（兩次） | 8、11 | 0.1、2.2 秒 | 5.0、3.2 秒 | 0 / 0 / 0 |
| PgBouncer 停止 | 1 | — | < 1 秒 | 0 / 0 / 0 |
| HAProxy 停止 | 9 | 0.1 秒 | < 1 秒 | 0 / 0 / 0 |
| 主庫計畫性切換（確認沒有退步） | 99 | 2.0 秒 | 2.3 秒 | 0 / 0 / 0 |
| 主庫當掉（同上） | 877 | 22.5 秒 | 22.9 秒 | 0 / 0 / 0 |

- 「PgBouncer 卡住」與第一次「HAProxy 卡住」在下表第 1、5 項修正之前測得，其餘為最終版。
- 503 發生期間以請求送出的時間計；卡住時請求會先等 2–3 秒才得到 503。
- 下單吞吐：兩條路徑 169 單/秒，只剩一條 188 單/秒（各測一次，差距在平常的波動範圍 140–190 內），單一路徑足以承擔全部流量。
- 兩條路徑各壞一個元件（全部中斷）：立即回 503；任一條恢復後 1.0 秒恢復服務。
- `haproxy` 停止時 `alembic` 自動改走 `haproxy2`。

**過程中找到的問題**

| 問題 | 影響 | 修正 |
|---|---|---|
| HAProxy 停止時 PgBouncer 仍接受登入，查詢才失敗 | 新連線一直建立到壞的路徑，53 個 503、持續 0.9 秒 | 新連線先執行 `SELECT 1` 才使用；遇到斷線立即探測 |
| 卡住的連線握著庫存鎖 | 改走正常路徑後，同一商品的下單仍卡住 | `idle_in_transaction_session_timeout: 5s` |
| PgBouncer 把「查無此名稱」快取 15 秒 | HAProxy 恢復後還要再斷 13.7 秒 | `dns_nxdomain_ttl = 1`，降為 1.0 秒 |
| Python 3.11 的 `asyncio.wait_for` 會吞掉取消（重現 105/300 次） | app 關閉時可能卡住；原有的副本探測也有同樣寫法 | 改用 `asyncio.timeout`（0/300 次） |
| 卡住後 asyncpg 狀態錯亂、COMMIT 沒送出 | 回 500 | 視為資料庫暫時無法使用，回 503 |

**限制**
- 全部在同一台主機上測試；主機故障、網路分割沒有測試。
- nginx 仍只有一個，app 主機仍是單點。

### 7.38 管理員停用帳號與調整角色

**先修正的漏洞**：`POST /auth/register` 直接採用 client 傳來的 `role`，任何人都能註冊成 `admin`（實測可重現）。
現在註冊只接受 `buyer` / `seller`，管理員由既有管理員或主機指令指定。既有環境需檢查管理員名單（README「管理員」）。

**立即生效**：使用者資料有兩層快取（worker 記憶體 5 秒；Redis 60 秒，秒殺預熱最長約 7 分鐘），只刪快取不夠：
其他 worker 的記憶體刪不到，而且同時進行的讀取可能把舊資料寫回。

- commit 前先在狀態 Redis 寫入標記 `bl:user:<id>`，保留時間比任何使用者快取都長；寫入失敗就不變更（503）。
- 每個請求本來就要對黑名單執行一條 `EXISTS`，現在同一條指令多查這個 key，平常不增加 Redis 來回。有標記時略過所有快取、直接查 DB。
- 換發 refresh token 改為一律以 DB 為準。

**賣家**：停用或不再是賣家時，同一個交易內下架商品、提前結束秒殺，否則買家仍能付款卻沒有人出貨。

**實測**（2 台 app 多個 worker，真實 PostgreSQL / Redis）

| 項目 | 結果 |
|---|---|
| 停用後立即對兩台 app 送 40 個請求（之前都已快取） | 全部 401 |
| 停用一位有 3 個商品、2 場秒殺的賣家 | 35 ms；商品頁 404、購物車無法結帳、兩場秒殺回 410、剩餘名額還回庫存 |
| 降為買家後立即在另一台 app 新增商品 | 403 |
| 兩個管理員同時互相停用，10 次 | 每次只有一個成功，系統不會失去所有管理員 |

**限制**
- ~~重新啟用後，停用前發出的 token 會恢復可用~~：已由 7.39 的 token 版本解決。
- 停用時正在處理中的請求會正常完成。

### 7.39 修改密碼與登出所有裝置

**做法**：`users.token_version`，每個 token 帶著發出時的版本（`ver`）。改密碼、登出所有裝置、管理員停用帳號時 +1，先前發出的 token 全部失效。

- **不逐一註銷 token**：伺服器沒有記錄發出過哪些 token。
- **不用「某時間之前發出的都無效」**：會受各主機時鐘誤差影響，同一秒內的登入也分不出先後。
- **沿用 7.38 的標記讓所有 worker 立即生效**，平常不增加 Redis 指令；標記寫不進去就不變更（503）。
- 登入時，版本與密碼雜湊在同一次讀取取得：驗證期間密碼被改掉的話，發出的 token 版本已過期、不能使用。

**一併修正**：調整 bcrypt cost 後，登入會重新雜湊密碼並無條件寫回，若同時間密碼剛被修改，會蓋回舊密碼。現在只在雜湊仍是剛驗證的那一個時才寫入。

**實測**（2 台 app 多個 worker，真實 PostgreSQL / Redis）

| 項目 | 結果 |
|---|---|
| 改密碼後，以兩台裝置的舊 token 立即送 80 個請求 | 全部 401；新 token 全部 200 |
| 登出所有裝置後立即送 80 個請求 | 全部 401；API 本身 13 ms |
| 改密碼 API | 561 ms，幾乎都是兩次 bcrypt（期間不佔 DB 連線） |
| 改密碼途中以舊密碼登入 / refresh，取得 45 個 token | 事後可用的 0 個 |
| 3 個請求同時改成不同密碼，6 輪 | 每輪只有一個成功，且該密碼可登入 |
| 登入重新雜湊與改密碼同時發生，6 輪 | 新密碼沒有被蓋掉 |
| 停用再啟用後使用舊 token | 401 |
| 狀態 Redis 連不上 | 503，DB 沒有變更 |
| 連續猜目前密碼 | 第 6 次起 429 |

**限制**：沒有自助的「忘記密碼」流程（需要寄信服務），需由管理員重設（7.40）。

### 7.40 管理員重設密碼

**做法**：重設時產生一組隨機臨時密碼（約 79 bits，24 小時有效），原本的密碼與所有 token 立即失效。

- **臨時密碼不能登入**，只能在 `POST /auth/temporary-password/exchange` 換成新密碼。因此不需要「限制權限的登入狀態」，也不必在每個請求檢查是否該改密碼；一般請求的成本不變。
- **換密碼的 API 不看帳號的登入失敗次數**：否則盜用者持續以錯誤密碼登入，就能擋住使用者取回帳號。臨時密碼無法猜中，bcrypt 的 CPU 由每個 IP 的限流保護。這個 API 也不接受一般密碼，不會成為繞過登入鎖定的管道。
- **管理員的密碼只能在主機上重設**，避免一個管理員冒用另一個管理員、讓稽核紀錄失真。
- 明文只出現在回應一次；log 與稽核紀錄都沒有。

**實測**（2 台 app 多個 worker，真實 PostgreSQL / Redis）

| 項目 | 結果 |
|---|---|
| 重設後立即以舊 token 送 40 個請求 | 全部 401 |
| 帳號因登入失敗被鎖時，以臨時密碼取回 | 成功，並解除鎖定 |
| 重設與盜用者改密碼、登入同時發生，6 輪 | 事後盜用者的 token 與密碼都不能用 |
| 3 個請求同時使用同一組臨時密碼，5 輪 | 每輪只有一個成功 |
| 重複使用、前一組、過期的臨時密碼 | 全部拒絕 |
| 在 app、nginx、PostgreSQL、PgBouncer 的 log 搜尋臨時密碼 | 0 筆 |

**限制**：拿到臨時密碼的人就能設定新密碼，管理員交付前必須自行確認對方身分。管理員也能藉此取得一般使用者的帳號，事後可由稽核紀錄追查。

### 7.41 套件漏洞升級與 CI

**升級前**：掃描實際安裝的所有套件，9 個有已知漏洞：`python-multipart`、`starlette`、`fastapi`、`anyio`、`python-jose`、`ecdsa`、`cryptography`、`gunicorn`、`pytest`。升級後為 0。

| 處理 | 套件 |
|---|---|
| 升級 | fastapi 0.104 → 0.168、starlette 0.27 → 1.11、python-multipart 0.0.6 → 0.0.37、anyio、pydantic 2.5 → 2.14（fastapi 要求）、pytest、httpx |
| 改用 PyJWT | python-jose 與它相依的 ecdsa 有尚無修正版的漏洞。token 格式相同，已登入的使用者不受影響 |
| 移除（沒有使用） | gunicorn、cryptography、python-decouple、psycopg2-binary |
| 不進正式 image | pytest、pytest-asyncio、httpx（改放 `requirements-dev.txt`） |

間接套件也鎖定版本：原本每次 build 都可能裝到不同版本，掃描結果與實際部署的內容不一定相同。

**升級過程中發現並處理**

- FastAPI 新版的 `app.routes` 不再展開 `include_router` 的路由，指標與 log 的路由會全部變成 `unknown`，面板與告警無聲失效。改用 `iter_route_contexts`，並補上以真實 app 驗證的測試。
- FastAPI 新版內建 telemetry 且預設開啟，會與既有的 tracing 重複產生 span，已關閉。
- 沒有 `.dockerignore`，`COPY . .` 會把 `docker/secrets/`（所有密碼與金鑰）和 `.git` 打包進 image。現在只放行 app 需要的檔案。
- 使用正式 Dockerfile 時，`order_expirer` 與 `flash_sale_worker` 永遠是 `unhealthy`（健康檢查連的是 API 的 port），改為檢查各自的 metrics port。
- Dockerfile 移除用不到的 gcc / g++，image 741 → 384 MB。

**API 行為差異**（OpenAPI 比對，路由、參數、主體與回應欄位都相同）

- 沒有帶 token：403 → 401（附 `WWW-Authenticate`）。
- JSON 主體沒有 `Content-Type`：原本仍會解析，現在回 422。

**效能 A/B**（同一台 VM，新舊交替各 2 輪、每種請求 5 秒、16 條連線，平均值）

| 請求 | 舊 | 新 | 每請求 app CPU 舊 → 新 |
|---|---|---|---|
| `/auth/me` | 939/s | 988/s | 1.49 → 1.61 ms |
| 商品列表 | 1,286/s | 1,305/s | 0.88 → 0.99 ms |
| 商品詳情 | 1,352/s | 1,407/s | 0.77 → 0.84 ms |
| 購物車 | 725/s | 720/s | 2.48 → 2.71 ms |
| 加入購物車 + 下單 | 163/s | 165/s | 9.91 → 10.29 ms |

吞吐差異在誤差範圍內；CPU 每請求約多 0.1–0.4 ms，是新版框架的成本。

## 8. 驗收指標（建議）

修正後以相同腳本（`loadtest/`）重跑，目標：

| 項目 | 現況 | Phase 1 目標 | Phase 2 目標 |
|---|---|---|---|
| login 期間 `/health` p99 | 830 ms | < 20 ms | < 20 ms |
| 搶購超賣 | 74/50 | **0 超賣** | 0 超賣 |
| 400 users search 失敗率 | 99.3% | < 1% | 0% |
| search RPS | 76 | 76（不變） | > 1,000 |
| products list p99 | 83 ms | < 80 ms | < 20 ms（cache hit）→ **9 ms**（10 users，7.19） |

## 9. 重現方式

```bash
pip install locust httpx
cd docker && cp .env.example .env && ./generate_secrets.sh   # 一般設定 + Docker secrets（見 7.18）
docker compose up -d
# 建表
docker compose exec app1 alembic upgrade head

# 壓測模式：疊加 docker-compose.loadtest.yml，豁免壓測來源的 nginx 與 app 兩層限流
# （預設豁免 docker bridge 網段；遠端壓測機請設 LOADTEST_EXEMPT_CIDRS 並編輯 nginx-ratelimit-exempt.loadtest.conf）
docker compose -f docker-compose.yml -f docker-compose.loadtest.yml up -d

# 建立測試帳號
python ../loadtest/create_users.py http://localhost 200
# 逐 endpoint 壓測：run.sh <label> <UserClass> <users> <host> [secs]
../loadtest/run.sh list ProductList 50 http://localhost 25
../loadtest/run.sh cartadd CartAdd 50 http://localhost 30
../loadtest/run.sh login Login 20 http://localhost 25
../loadtest/run.sh order OrderCreate 50 http://localhost 30   # 每個 user 用不同帳號；BENCH_ORDER_ITEMS 設定每單商品數
# 混合流量容量曲線
for u in 100 300 500 800 1000; do ../loadtest/run.sh mix_$u Browse $u http://localhost 60; done

# 觀測性堆疊（Grafana http://localhost:3000、Prometheus http://localhost:9090、Loki http://localhost:3100）
docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d
docker compose exec postgres_master sh -c 'PGPASSWORD="$(cat /run/secrets/postgres_password)" psql -h haproxy -p 5000 -U postgres -d ecommerce -c "CREATE EXTENSION IF NOT EXISTS pg_stat_statements"'

# 壓測結束：不帶 loadtest 檔重新 up，恢復限流（有啟動觀測性堆疊時要一起帶，否則 app 的 tracing 會被關閉）
docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d app1 app2 nginx
```
