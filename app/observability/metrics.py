"""
Prometheus 指標。

uvicorn 以 --workers N 啟動時，每個 worker 是獨立的 process，各自有一份記憶體中的計數器；
Prometheus 抓 app:8000/metrics 只會打到其中一個 worker，數字會跳來跳去。
設定環境變數 PROMETHEUS_MULTIPROC_DIR 後，prometheus_client 改把數值寫到該目錄的 mmap 檔，
/metrics 輸出時彙總所有 worker。該目錄必須在 process 啟動前清空（見 docker/Dockerfile 的 CMD）。

label 只放基數有限的值：route 是路由樣板（/api/v1/products/{product_id}），不是實際路徑，
未匹配任何路由的請求一律標為 "unmatched"，避免掃描器打出無限多種 label 撐爆 Prometheus。
"""
import os

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

_MULTIPROC_DIR = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
if _MULTIPROC_DIR:
    # 未經 Dockerfile CMD 啟動（例如本機直接跑 uvicorn / pytest）時目錄可能不存在
    os.makedirs(_MULTIPROC_DIR, exist_ok=True)

LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

# ---- HTTP ------------------------------------------------------------------
HTTP_REQUESTS = Counter(
    "http_requests_total", "HTTP requests", ["method", "route", "status"]
)
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds", "HTTP request latency", ["method", "route"],
    buckets=LATENCY_BUCKETS,
)
HTTP_IN_PROGRESS = Gauge(
    "http_requests_in_progress", "HTTP requests being processed", multiprocess_mode="livesum"
)

# ---- Database --------------------------------------------------------------
DB_QUERIES = Counter(
    "db_queries_total", "SQL statements executed, by HTTP route", ["route"]
)
DB_QUERY_SECONDS = Counter(
    "db_query_seconds_total", "Time spent executing SQL statements, by HTTP route", ["route"]
)
# pool=primary|replica
DB_POOL_IN_USE = Gauge(
    "db_pool_connections_in_use", "DB connections checked out of the pool", ["pool"], multiprocess_mode="livesum"
)
# 唯讀副本（app/db_replica.py）。每個 worker 各自探測：healthy 取 livemin（任一 worker 判定不可用即為 0），
# lag 取 livemax。lag 為最近一次成功探測的值。
DB_REPLICA_HEALTHY = Gauge(
    "db_replica_healthy", "1 if lag-tolerant reads are routed to the replica", multiprocess_mode="livemin"
)
DB_REPLICA_LAG = Gauge(
    "db_replica_lag_seconds", "Replica replay lag seen by the last successful probe", multiprocess_mode="livemax"
)
# target：replica = 由副本回應；primary_unhealthy = 副本不可用，直接查主庫；primary_error = 副本查詢失敗後改查主庫；
# replica_stale = 主庫中斷，由（可能落後的）副本回應
DB_REPLICA_READS = Counter(
    "db_replica_reads_total", "Lag-tolerant reads, by where they were served", ["target"]
)
DB_UNAVAILABLE = Counter(
    "db_unavailable_responses_total", "Requests answered 503 because the database was unavailable (failover, restart)"
)
DB_ENDPOINT_UP = Gauge(
    "db_endpoint_up", "1 if this database path (PgBouncer + HAProxy) is in use", ["pool", "endpoint"],
    multiprocess_mode="livemin",
)
DB_ENDPOINT_FAILOVERS = Counter(
    "db_endpoint_failovers_total", "Times a process stopped using a database path after failed probes", ["pool", "endpoint"]
)
DB_POOL_TIMEOUTS = Counter(
    "db_pool_timeouts_total", "Requests that could not get a DB connection within DB_POOL_TIMEOUT"
)

# ---- Redis / rate limiting -------------------------------------------------
REDIS_ERRORS = Counter(
    "redis_errors_total", "Redis errors, by component", ["component"]
)
# Redis circuit breaker（app/redis_breaker.py）。redis=state|cache
# state：0 closed、1 half_open、2 open；livemax = 所有存活 worker 中最糟的狀態
REDIS_CIRCUIT_STATE = Gauge(
    "redis_circuit_state", "Redis circuit breaker state (0 closed, 1 half-open, 2 open)", ["redis"],
    multiprocess_mode="livemax",
)
REDIS_CIRCUIT_OPENED = Counter(
    "redis_circuit_opened_total", "Times the Redis circuit breaker opened", ["redis"]
)
REDIS_CIRCUIT_REJECTED = Counter(
    "redis_circuit_rejected_total", "Redis calls failed fast because the circuit was open", ["redis"]
)
REDIS_WAIT_UNACKED = Counter(
    "redis_wait_unacknowledged_total", "Blacklist writes not acknowledged by enough replicas in time", ["operation"]
)
RATE_LIMITED = Counter(
    "rate_limit_rejections_total", "Requests rejected by the application rate limiter", ["limit"]
)

# 商品快取：kind=detail|list，result=hit|negative_hit|miss|error|invalidated
PRODUCT_CACHE = Counter(
    "product_cache_requests_total", "Product cache lookups and invalidations", ["kind", "result"]
)

# 已登入請求取得使用者資料的來源：local（worker 記憶體）/ redis（快取 Redis）/ db（都未命中）
AUTH_USER_LOOKUP = Counter("auth_user_lookup_total", "Where get_current_user found the user record", ["source"])

# ---- 密碼雜湊（bcrypt）------------------------------------------------------
_HASH_BUCKETS = (0.025, 0.05, 0.1, 0.2, 0.3, 0.5, 1.0, 2.0, 5.0)
PASSWORD_HASH_SECONDS = Histogram(
    "password_hash_duration_seconds", "bcrypt verify / hash execution time", ["op"], buckets=_HASH_BUCKETS
)
PASSWORD_HASH_WAIT = Histogram(
    "password_hash_queue_wait_seconds", "Time waiting for a password hashing slot", ["op"], buckets=_HASH_BUCKETS
)
PASSWORD_HASH_REJECTED = Counter(
    "password_hash_rejected_total", "Logins / registrations rejected with 503: hashing queue full", ["op"]
)
PASSWORD_REHASHED = Counter(
    "password_rehashed_total", "Password hashes upgraded to the current BCRYPT_ROUNDS on login"
)

# ---- Business --------------------------------------------------------------
ORDER_TRANSITIONS = Counter(
    "order_status_transitions_total", "Order status transitions", ["from_status", "to_status"]
)
# 帶 Idempotency-Key 的下單被判定為重送、回傳既有訂單的次數。
# kind=sequential：前一次已完成；kind=concurrent：與前一次同時送達（使用者連點、client 逾時重試）
IDEMPOTENT_REPLAYS = Counter(
    "order_idempotent_replays_total", "Order creations answered with an existing order", ["kind"]
)
# 購物車含多個賣家、結帳時拆成多筆訂單的次數
CHECKOUT_SPLIT = Counter("checkout_split_total", "Checkouts split into one order per seller")


# ---- 秒殺（app/services/flash_sale.py） ----------------------------------------
# API 端搶購結果。outcome：accepted（取得名額，等待 worker 建單）、sold_out、sold_out_cached（本 worker
# 已知售完，未問 Redis）、duplicate（已搶過）、not_started、ended、not_found
FLASH_PURCHASES = Counter(
    "flash_sale_purchases_total", "Flash sale purchase attempts, by outcome", ["outcome"]
)
# worker 端（app/jobs/flash_sale_worker.py 以單程序 registry 匯出）。outcome：confirmed、duplicate（重複投遞，
# 訂單已存在）、failed（名額已放回）
FLASH_ORDERS = Counter(
    "flash_sale_orders_total", "Flash sale reservations processed by the worker, by outcome", ["outcome"]
)

# 秒殺是部署後突然湧入的短時間流量：label 若在第一次 inc() 才建立，Prometheus 抓到的第一個值就已經是幾百，
# increase() / rate() 沒有前一個樣本可比、整段搶購算成 0（實測 1,000 個 accepted 在 dashboard 顯示 0）。
# 啟動時先把所有 outcome 建成 0。
FLASH_PURCHASE_OUTCOMES = ("accepted", "sold_out", "sold_out_cached", "duplicate", "not_started", "ended", "not_found")
FLASH_ORDER_OUTCOMES = ("confirmed", "duplicate", "failed")
for _o in FLASH_PURCHASE_OUTCOMES:
    FLASH_PURCHASES.labels(_o)
for _o in FLASH_ORDER_OUTCOMES:
    FLASH_ORDERS.labels(_o)


def render() -> tuple[bytes, str]:
    if _MULTIPROC_DIR:
        from prometheus_client import multiprocess

        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
    else:
        registry = REGISTRY
    return generate_latest(registry), CONTENT_TYPE_LATEST
