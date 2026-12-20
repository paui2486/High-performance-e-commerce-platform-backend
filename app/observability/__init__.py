"""
觀測性：Prometheus metrics、結構化（JSON）log、request id、每個請求的 DB 統計。

- metrics.py    指標定義與 /metrics 輸出（支援 uvicorn 多 worker 的 multiprocess 模式）
- context.py    每個請求的 context（request id、user id、DB 查詢次數 / 耗時）
- middleware.py 純 ASGI middleware：計時、記錄指標、寫 access log、回傳 X-Request-ID
- db.py         SQLAlchemy event：DB 查詢統計、連線池使用量
- log.py        JSON log formatter 與 logging 設定
"""
