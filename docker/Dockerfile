# ============================================================================
# 高流量電商平台 - Dockerfile (簡化版 - 使用 Uvicorn)
# ============================================================================

FROM python:3.11-slim

# 設定工作目錄
WORKDIR /app

# 設定環境變數
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# 安裝系統依賴
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    curl \
    && rm -rf /var/lib/apt/lists/*

# 複製依賴檔案
COPY requirements.txt .

# 升級 pip 並安裝 Python 依賴
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# 複製應用程式碼
COPY . .

# 建立非 root 使用者
RUN useradd --create-home --shell /bin/bash app && \
    chown -R app:app /app

# 切換到非 root 使用者
USER app

# 暴露埠號
EXPOSE 8000

# 健康檢查
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Prometheus 多 worker 模式：各 worker 把指標寫到這個目錄，/metrics 彙總輸出。
# 目錄必須在 worker 啟動前清空，否則會殘留上一次執行（已結束 process）的數值。
ENV PROMETHEUS_MULTIPROC_DIR=/tmp/prometheus_multiproc

# 使用 Uvicorn 啟動
# --no-access-log：access log 改由 app 的 ObservabilityMiddleware 以 JSON 輸出（含 route、DB 統計、request_id）
# --forwarded-allow-ips "*"：app 容器不對外開 port，只有 nginx 連得到；
#   nginx 以 $remote_addr 覆寫 X-Forwarded-For（見 docker/nginx.conf），client 無法偽造來源 IP
# --timeout-keep-alive 75：必須大於 nginx upstream 的 keepalive_timeout（60s）。
#   uvicorn 預設 5 秒就關閉閒置連線，nginx 仍會重用它而收到 connection reset（GET 會重試，POST 直接 502）
CMD ["sh", "-c", "rm -rf \"$PROMETHEUS_MULTIPROC_DIR\" && mkdir -p \"$PROMETHEUS_MULTIPROC_DIR\" && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 2 --log-level info --no-access-log --timeout-keep-alive 75 --proxy-headers --forwarded-allow-ips '*'"]
