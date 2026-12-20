"""
JSON 結構化 log。每一行都是一個 JSON 物件，方便 Loki / ELK / CloudWatch 直接解析與查詢。
請求期間的 log 自動帶上 request_id（與 nginx access log、回應 header X-Request-ID 相同），
可以從 nginx 的一行 log 一路追到 app 的錯誤堆疊。
有記錄中的 trace 時再帶上 trace_id / span_id（app/observability/tracing.py），Grafana 可從 log 跳到 trace。
"""
import json
import logging
import sys
import time

from app.observability import context
from app.observability.tracing import current_ids


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        ctx = context.current()
        if ctx is not None:
            data["request_id"] = ctx.request_id
            if ctx.user_id is not None:
                data["user_id"] = ctx.user_id
        ids = current_ids()
        if ids is not None:
            data["trace_id"], data["span_id"] = ids
        fields = getattr(record, "fields", None)
        if fields:
            data.update(fields)
        if record.exc_info:
            data["exc"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False, default=str)


def setup_logging(level: str = "INFO", fmt: str = "json") -> None:
    handler = logging.StreamHandler(sys.stdout)
    if fmt == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    # Redis circuit breaker 開啟期間，各元件每個請求一筆的「Redis 不可用」warning 不輸出（breaker 自己會記開關）
    from app.redis_breaker import SuppressCircuitOpenLogs
    handler.addFilter(SuppressCircuitOpenLogs())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
