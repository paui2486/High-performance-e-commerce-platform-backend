import os
from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings
from pydantic import Field, PostgresDsn, field_validator, model_validator
from typing import Any, Dict, Optional

# 可以改由檔案提供的機密設定：設定 <名稱>_FILE=/run/secrets/... 時，從檔案讀取。
# 正式部署用 Docker secrets 掛載（docker/docker-compose.yml），密碼不出現在環境變數，
# docker inspect、/proc/<pid>/environ、錯誤回報附帶的環境資訊都看不到。
SECRET_FIELDS = (
    "SECRET_KEY",
    "JWT_SECRET_KEY",
    "DATABASE_WRITE_PASSWORD",
    "DATABASE_READ_PASSWORD",
    "DATABASE_REPLICA_PASSWORD",
    "REDIS_PASSWORD",
    "REDIS_CACHE_PASSWORD",
    "REDIS_SENTINEL_PASSWORD",
)


def _read_secret_file(name: str, path: str) -> str:
    try:
        value = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        # 啟動即失敗並指出是哪個設定：比帶著空密碼啟動、之後連線一直被拒絕好查
        raise ValueError(f"{name}_FILE={path} 無法讀取：{exc.strerror}") from None
    value = value.rstrip("\r\n")  # 只去掉檔尾換行（echo / 編輯器會加），密碼本身的空白保留
    if not value:
        raise ValueError(f"{name}_FILE={path} 是空檔案")
    return value


def _first_host(value: Optional[str]) -> str:
    """URL 只放得下一個 host；多個 host 時由 app/db_endpoints.py 在建立連線時決定。"""
    return (value or "").split(",")[0].strip().partition(":")[0]


class Settings(BaseSettings):
    APP_NAME: str = "E-commerce Platform"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False
    SECRET_KEY: str
    
    # 可用逗號列出多個 PgBouncer（host 或 host:port）：平均分擔，任一個故障時自動改走其他的（app/db_endpoints.py）。
    # DATABASE_REPLICA_HOST、DATABASE_MIGRATION_HOST 相同
    DATABASE_WRITE_HOST: str = "localhost"
    DATABASE_WRITE_PORT: int = 5432
    # Alembic migration 直連 PostgreSQL 用（經 PgBouncer transaction pooling 時，長時間持有鎖的
    # migration、CREATE INDEX CONCURRENTLY 都應該繞過它）。未設定時沿用 DATABASE_WRITE_HOST / PORT。
    DATABASE_MIGRATION_HOST: Optional[str] = None
    DATABASE_MIGRATION_PORT: int = 5432
    DATABASE_WRITE_USER: str = "postgres"
    DATABASE_WRITE_PASSWORD: str
    DATABASE_WRITE_NAME: str = "ecommerce"
    DATABASE_WRITE_URI: Optional[str] = None
    
    DATABASE_READ_HOST: str = "localhost"
    DATABASE_READ_PORT: int = 5433
    DATABASE_READ_USER: str = "postgres"
    DATABASE_READ_PASSWORD: str
    DATABASE_READ_NAME: str = "ecommerce"
    DATABASE_READ_URI: Optional[str] = None

    # 串流複寫的唯讀副本（docker/postgres/patroni.yml）。未設定 DATABASE_REPLICA_HOST = 不使用副本，
    # 所有讀取走主庫。只有能容忍落後的讀取（商品列表 / 搜尋）走副本，見 app/db_replica.py；
    # 帳號密碼未設定時沿用 DATABASE_READ_*（副本是主庫的實體複本，帳號密碼相同）。
    DATABASE_REPLICA_HOST: Optional[str] = None
    # 多個 host 時：每隔幾秒探測每條路徑、單次探測上限、連續失敗幾次判定故障（卡住時約 3 秒內發現）
    DATABASE_ENDPOINT_CHECK_INTERVAL: float = Field(default=0.5, gt=0)
    DATABASE_ENDPOINT_TIMEOUT: float = Field(default=1.0, gt=0)
    DATABASE_ENDPOINT_FAILURES: int = Field(default=2, ge=1)
    DATABASE_REPLICA_PORT: int = 5432
    DATABASE_REPLICA_USER: Optional[str] = None
    DATABASE_REPLICA_PASSWORD: Optional[str] = None
    DATABASE_REPLICA_NAME: str = "ecommerce"
    # 每個 worker 每隔 REPLICA_CHECK_INTERVAL_SECONDS 探測一次副本；落後超過 REPLICA_MAX_LAG_SECONDS、
    # 未在串流、探測失敗或逾時，就改走主庫，直到下一次探測正常。
    # 列表快取另有 PRODUCT_LIST_CACHE_TTL，使用者看到的列表最多舊兩者相加。
    REPLICA_MAX_LAG_SECONDS: float = 5.0
    REPLICA_CHECK_INTERVAL_SECONDS: float = 1.0
    # 副本上單一查詢的上限：副本卡住（或 PgBouncer 連不上副本而排隊）時快速失敗並改查主庫
    REPLICA_QUERY_TIMEOUT_SECONDS: float = 2.0
    
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    # ACL 使用者（docker/redis/）。未設定時以 default 使用者 + requirepass 認證（本機開發）
    REDIS_USERNAME: Optional[str] = None
    REDIS_PASSWORD: Optional[str] = None
    REDIS_DB: int = 0
    # 狀態 Redis 高可用（app/redis_sentinel.py）：Sentinel 位址「host:port,host:port」。
    # 設定後由 Sentinel 告知目前的主節點，不使用 REDIS_HOST / REDIS_PORT；未設定 = 單機模式
    REDIS_SENTINELS: Optional[str] = None
    REDIS_SENTINEL_MASTER: str = "state"
    REDIS_SENTINEL_USERNAME: Optional[str] = None
    REDIS_SENTINEL_PASSWORD: Optional[str] = None
    # 黑名單寫入（登出 / refresh）要等幾個副本確認，以及最多等多久（ms，須小於 REDIS_SOCKET_TIMEOUT）。
    # 複寫是非同步的：不等的話，主節點在複寫前掛掉，已登出的 token 會在新主節點上重新生效。0 = 不等（單機模式）
    REDIS_WAIT_REPLICAS: int = Field(default=0, ge=0)
    REDIS_WAIT_TIMEOUT_MS: int = Field(default=300, ge=1)
    # 快取用 Redis（使用者快取，未來的商品快取）。與上面的「狀態 Redis」分開：
    # - 狀態 Redis（token 黑名單、限流計數）必須設 maxmemory-policy noeviction，絕不能被淘汰，
    #   否則記憶體壓力下黑名單被 LRU 淘汰，已登出的 token 會重新生效
    # - 快取 Redis 設 allkeys-lru，滿了淘汰最久未用的 key 即可
    # 未設定時沿用 REDIS_HOST / REDIS_PORT（本機開發用；正式部署請分開）
    REDIS_CACHE_HOST: Optional[str] = None
    REDIS_CACHE_PORT: Optional[int] = None
    REDIS_CACHE_DB: int = 0
    # 快取 Redis 的帳號密碼；未設定時沿用 REDIS_USERNAME / REDIS_PASSWORD
    REDIS_CACHE_USERNAME: Optional[str] = None
    REDIS_CACHE_PASSWORD: Optional[str] = None
    # Redis 指令正常在 1 ms 內完成。沒有 timeout 時，Redis 卡住（網路分割、慢指令阻塞）會讓請求無限期等待，
    # fail-open / fail-closed 都來不及發生，請求在 app 內堆積直到整個服務不可用。
    REDIS_SOCKET_TIMEOUT: float = 0.5
    REDIS_CONNECT_TIMEOUT: float = 0.5
    # Redis circuit breaker（app/redis_breaker.py）：連續失敗這麼多次後，這段時間內不再連 Redis、直接走故障分支
    REDIS_BREAKER_ENABLED: bool = True
    REDIS_BREAKER_FAILURE_THRESHOLD: int = 5
    REDIS_BREAKER_RESET_SECONDS: float = 5.0
    
    # 密碼雜湊（app/utils/security.py）。bcrypt cost 每 +1 運算時間加倍：10 ≈ 58 ms、11 ≈ 113 ms、12 ≈ 229 ms（單核實測）。
    # 改變後，既有帳號在下次登入成功時自動以新的 cost 重新雜湊。OWASP 建議 bcrypt cost 至少 10。
    BCRYPT_ROUNDS: int = Field(default=12, ge=10, le=15)
    TEMPORARY_PASSWORD_TTL_HOURS: int = Field(default=24, ge=1, le=168)   # 管理員重設的臨時密碼有效時間
    PASSWORD_HASH_THREADS: int = Field(default=2, ge=1)        # 每個 worker 同時進行的 bcrypt 數
    PASSWORD_HASH_QUEUE_TIMEOUT: float = 2.0                   # 等待名額超過此秒數回 503
    PASSWORD_HASH_NICE: int = Field(default=5, ge=0, le=19)    # bcrypt 執行緒的 nice：越大越讓 CPU 給其他 API（見效能報告 7.21）

    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    
    # 應用層限流（app/ratelimit.py）。nginx 另有 per-IP 限流（docker/nginx.conf）。
    RATE_LIMIT_ENABLED: bool = True
    # 不受應用層限流的來源網段（逗號分隔 CIDR），例如壓測機、內部健康檢查。預設不豁免任何來源。
    RATE_LIMIT_EXEMPT_CIDRS: str = ""

    # 未付款訂單逾時取消（app/jobs/expire_orders.py，由 order_expirer 容器執行）
    # 下單即扣庫存；超過期限未付款的訂單自動取消並歸還庫存，避免「下單不付款」佔住庫存。
    ORDER_PAYMENT_TIMEOUT_MINUTES: int = 30
    ORDER_EXPIRY_INTERVAL_SECONDS: float = 30.0   # 掃描間隔
    ORDER_EXPIRY_BATCH_SIZE: int = 200            # 每筆交易最多處理的訂單數（交易短、鎖持有時間短）
    ORDER_EXPIRY_SWEEP_TIMEOUT_SECONDS: float = 60.0  # 單輪上限：DB 卡住（半斷線）時放棄本輪，下輪重試
    ORDER_EXPIRER_METRICS_PORT: int = 9101

    # 秒殺（app/services/flash_sale.py、app/jobs/flash_sale_worker.py）
    # 搶購只做 Redis 原子判斷（Lua），成功者進 Redis Stream，由 flash_sale_worker 批次建立訂單。
    FLASH_SALE_MAX_DURATION_HOURS: int = 168          # 單場活動最長 7 天
    FLASH_SALE_MAX_QUOTA: int = 100_000
    # 搶購結果（fs:res:<id>）保留時間：client 以 reservation_id 輪詢，過期後只能查訂單列表
    FLASH_RESERVATION_TTL_SECONDS: int = 3600
    # 同一個 worker 內，某場活動售完後這段時間內的請求直接回 410，不再問 Redis（售完後的請求洪峰）。
    # 有預約失敗把名額放回時，最多晚這麼久才能再被搶到
    FLASH_SOLD_OUT_CACHE_SECONDS: float = 1.0
    FLASH_WORKER_BATCH_SIZE: int = 500                # 每批最多處理的搶購數（一筆交易）
    FLASH_WORKER_BLOCK_MS: int = 1000                 # XREADGROUP 沒有新資料時最多等多久
    # 其他 worker 認領後超過這段時間仍未確認（ack）的搶購，視為該 worker 已死，改由自己處理
    FLASH_WORKER_CLAIM_IDLE_MS: int = 60_000
    FLASH_WORKER_METRICS_PORT: int = 9102
    # 活動結束多久之後才結算（把沒賣出的 quota 還回商品庫存）。結算前還會確認該活動已沒有處理中的搶購；
    # 這段緩衝也涵蓋 Redis（TIME）與 PostgreSQL（now()）之間的時鐘差
    FLASH_FINALIZE_GRACE_SECONDS: int = 30
    # 開賣前預熱使用者快取（app/services/flash_sale.py prewarm_flash_sales，由 order_expirer 每輪執行）：
    # 開賣瞬間上千位買家同時第一次呼叫 API，使用者快取冷的話每人各查一次 DB，搶購延遲約翻倍（報告 §7.26）。
    # 在開賣前 LEAD 秒內，把登記關注（POST /flash-sales/{id}/subscribe）的買家一次載入快取。
    # LEAD 必須大於 ORDER_EXPIRY_INTERVAL_SECONDS，否則可能在開賣後才輪到預熱。
    FLASH_PREWARM_LEAD_SECONDS: int = Field(default=120, ge=10, le=3600)
    # 預熱的快取保留到開賣後多久（之後回到一般的 60 秒 TTL）。
    # 停用帳號、變更角色不受影響（立即生效，見 app/dependencies/auth.py 的 mark_user_changed）
    FLASH_PREWARM_HOLD_SECONDS: int = Field(default=300, ge=0, le=3600)
    FLASH_PREWARM_MAX_USERS: int = Field(default=100_000, ge=0)   # 單場最多預熱人數（快取 Redis 記憶體上限）

    # 購物車最多幾種不同商品（app/services/cart.py）。沒有上限時，任何帳號都能把購物車加到數千項，
    # 讓自己每次 GET /cart/ 都很貴（報告 §7.28）。已在購物車中的商品增加數量不受影響
    CART_MAX_ITEMS: int = Field(default=100, ge=1, le=10_000)

    # 商品讀取快取（app/services/product_cache.py，存在快取 Redis）
    PRODUCT_CACHE_ENABLED: bool = True
    PRODUCT_CACHE_TTL: int = 30            # 詳情；寫入後會主動失效，TTL 只是兜底
    PRODUCT_NEGATIVE_TTL: int = 10         # 不存在 / 已下架商品的 404 快取
    PRODUCT_LIST_CACHE_TTL: int = 10       # 列表不主動失效，價格 / 庫存最多舊這麼久

    # 已登入請求的使用者資料：每個 worker 的記憶體 L1 快取（app/dependencies/auth.py）。
    # 命中時省下一條快取 Redis 指令與 JSON 驗證（實測約 80 µs CPU / 請求）。
    # 0 = 停用。登出、管理員停用帳號 / 改角色不受影響（每個請求都查，立即生效）。
    USER_LOCAL_CACHE_TTL: float = Field(default=5.0, ge=0, le=60)
    USER_LOCAL_CACHE_MAX: int = Field(default=10000, ge=100)

    # 觀測性
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "json"          # json | text
    # 每個請求一行 app access log。實測在 1,000+ RPS 下吞吐量降 6–24%（JSON 序列化 + stdout 寫入），
    # 且 nginx 已有含 request_id 的 access log，因此預設關閉；慢請求與 5xx 永遠會記錄。
    ACCESS_LOG: bool = False
    SLOW_REQUEST_MS: float = 500.0    # 超過此值的請求以 WARNING 記錄
    # 分散式追蹤（app/observability/tracing.py）：OTLP gRPC 送到 Alloy，再轉 Tempo
    TRACING_ENABLED: bool = False
    TRACING_OTLP_ENDPOINT: str = "http://alloy:4317"
    # trace 起點的取樣比例（0–1）。0.1：滿載吞吐量約 -4%；1.0：約 -20%，配合 Alloy tail sampling 保留所有錯誤 / 慢請求
    TRACING_SAMPLE_RATIO: float = Field(default=0.1, ge=0, le=1)
    TRACING_MAX_QUEUE_SIZE: int = Field(default=16384, ge=512)
    TRACING_EXPORT_TIMEOUT_SECONDS: int = Field(default=5, ge=1, le=30)
    ENVIRONMENT: str = "production"
    
    # 每個 uvicorn worker 各自擁有一個 pool，app 端總連線數 = 容器數 × workers × (DB_POOL_SIZE + DB_MAX_OVERFLOW)。
    # 預設部署經 PgBouncer（docker/pgbouncer/pgbouncer.ini）：這些是連到 PgBouncer 的 client 連線（上限 max_client_conn），
    # PostgreSQL 端固定約 default_pool_size 條，擴充容器 / worker 不受 PostgreSQL max_connections 限制。
    # 直連 PostgreSQL 時總數必須小於 max_connections（預設 100，並保留管理用連線）。
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 10
    DB_POOL_TIMEOUT: int = 5  # 取不到連線時快速失敗，而不是讓請求排隊 30 秒
    DB_POOL_RECYCLE: int = 3600
    # pre-ping 會在每次從 pool 取出連線時多送 BEGIN / ; / ROLLBACK 三次來回（實測佔請求 DB 來回的一半）。
    # 關閉後若 DB 重啟，SQLAlchemy 偵測到斷線會讓整個 pool 失效重建，每個 worker 約只有一個請求受影響。
    # 網路環境會悄悄切斷閒置連線（例如雲端 NAT / 防火牆 idle timeout）時，請改設 True 或調低 DB_POOL_RECYCLE。
    DB_POOL_PRE_PING: bool = False
    
    @model_validator(mode="before")
    @classmethod
    def load_secret_files(cls, data: Any) -> Any:
        """<名稱>_FILE 指向的檔案內容填入 <名稱>。同時設定兩者視為設定錯誤，避免不知道實際用了哪一個。"""
        if not isinstance(data, dict):
            return data
        for name in SECRET_FIELDS:
            path = os.environ.get(f"{name}_FILE")
            if not path:
                continue
            if data.get(name) not in (None, ""):
                raise ValueError(f"{name} 與 {name}_FILE 只能擇一設定")
            data[name] = _read_secret_file(name, path)
        return data

    @field_validator("DATABASE_WRITE_URI", mode="before")
    @classmethod
    def assemble_write_db_connection(cls, v: Optional[str], info) -> Any:
        if isinstance(v, str) and v:
            return v
        values = info.data
        return f"postgresql+asyncpg://{values.get('DATABASE_WRITE_USER')}:{values.get('DATABASE_WRITE_PASSWORD')}@{_first_host(values.get('DATABASE_WRITE_HOST'))}:{values.get('DATABASE_WRITE_PORT')}/{values.get('DATABASE_WRITE_NAME')}"
    
    @field_validator("DATABASE_READ_URI", mode="before")
    @classmethod
    def assemble_read_db_connection(cls, v: Optional[str], info) -> Any:
        if isinstance(v, str) and v:
            return v
        values = info.data
        return f"postgresql+asyncpg://{values.get('DATABASE_READ_USER')}:{values.get('DATABASE_READ_PASSWORD')}@{_first_host(values.get('DATABASE_READ_HOST'))}:{values.get('DATABASE_READ_PORT')}/{values.get('DATABASE_READ_NAME')}"
    
    class Config:
        env_file = ".env"
        case_sensitive = True


@lru_cache()
def get_settings() -> Settings:
    return Settings()
