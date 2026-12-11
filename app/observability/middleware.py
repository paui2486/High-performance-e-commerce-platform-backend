"""
純 ASGI middleware（不用 Starlette 的 BaseHTTPMiddleware：後者每個請求多開一個 task 與記憶體 stream，
實測有明顯額外開銷，且會讓 contextvars 在 endpoint 內的修改傳不回來）。

每個請求：
1. 取 nginx 傳來的 X-Request-ID（沒有就自己產生），寫回回應 header
2. 記錄 http_requests_total / http_request_duration_seconds / in-progress
3. 記錄該路由的 SQL 次數與耗時
4. 寫一行 JSON access log；超過 SLOW_REQUEST_MS 或 5xx 以 WARNING / ERROR 等級輸出
"""
import json
import logging
import re
import time
import uuid

from app.observability import context
from app.observability.metrics import (
    DB_QUERIES,
    DB_QUERY_SECONDS,
    HTTP_IN_PROGRESS,
    HTTP_LATENCY,
    HTTP_REQUESTS,
)

access_logger = logging.getLogger("app.access")
error_logger = logging.getLogger("app.error")

_REQUEST_ID_HEADER = b"x-request-id"
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")
# 不計入 metrics 與 access log 的路徑（Prometheus 每幾秒抓一次，記錄只是雜訊）
_SKIP_PATHS = frozenset({"/metrics"})


class ObservabilityMiddleware:
    def __init__(self, app, access_log: bool = False, slow_request_ms: float = 500.0, debug: bool = False):
        self.app = app
        self.debug = debug
        self.access_log = access_log
        self.slow_request_s = slow_request_ms / 1000.0
        self._route_by_endpoint: dict | None = None

    @staticmethod
    def _build_route_map(app) -> dict:
        mapping = {}
        for route in getattr(app, "routes", []):
            ep = getattr(route, "endpoint", None)
            if ep is not None:
                mapping[ep] = getattr(route, "path", "unknown")
        return mapping

    def _route_label(self, scope) -> str:
        # Starlette 0.27 的 router 只把匹配到的 endpoint 寫進 scope，沒有路由樣板，
        # 因此以 endpoint → path 的對照表反查；路由在啟動後動態新增時重建一次。
        endpoint = scope.get("endpoint")
        if endpoint is None:
            return "unmatched"
        if self._route_by_endpoint is None or endpoint not in self._route_by_endpoint:
            self._route_by_endpoint = self._build_route_map(scope.get("app"))
        return self._route_by_endpoint.get(endpoint, "unknown")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in _SKIP_PATHS:
            await self.app(scope, receive, send)
            return

        request_id = None
        for name, value in scope["headers"]:
            if name == _REQUEST_ID_HEADER:
                candidate = value.decode("latin-1")
                if _VALID_REQUEST_ID.match(candidate):
                    request_id = candidate
                break
        if request_id is None:
            request_id = uuid.uuid4().hex
        rid_header = (_REQUEST_ID_HEADER, request_id.encode("latin-1"))

        ctx = context.RequestContext(request_id=request_id)
        token = context.bind(ctx)
        status_code = 500
        response_started = False

        async def send_wrapper(message):
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                message["headers"] = [*message.get("headers", ()), rid_header]
            await send(message)

        start = time.perf_counter()
        HTTP_IN_PROGRESS.inc()
        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            # 在這裡（request context 仍有效）處理未捕捉的例外：堆疊寫進帶 request_id 的 log，
            # 並回傳帶 X-Request-ID 的 500。若交給外層的 ServerErrorMiddleware，
            # log 與回應都會失去 request_id，最需要追查的錯誤反而無法對照。
            status_code = 500
            error_logger.error("Unhandled exception", exc_info=exc)
            if response_started:
                raise  # 回應已開始送出，無法改寫，只能中斷連線
            body = {"detail": "Internal server error",
                    "error": str(exc) if self.debug else "Something went wrong",
                    "request_id": request_id}
            await send({
                "type": "http.response.start",
                "status": 500,
                "headers": [(b"content-type", b"application/json"), rid_header],
            })
            await send({"type": "http.response.body", "body": json.dumps(body).encode()})
        finally:
            HTTP_IN_PROGRESS.dec()
            duration = time.perf_counter() - start
            method = scope["method"]
            route = self._route_label(scope)
            HTTP_REQUESTS.labels(method, route, str(status_code)).inc()
            HTTP_LATENCY.labels(method, route).observe(duration)
            if ctx.db_queries:
                DB_QUERIES.labels(route).inc(ctx.db_queries)
                DB_QUERY_SECONDS.labels(route).inc(ctx.db_seconds)

            if status_code >= 500:
                level = logging.ERROR
            elif duration >= self.slow_request_s:
                level = logging.WARNING
            elif self.access_log:
                level = logging.INFO
            else:
                level = None
            if level is not None and access_logger.isEnabledFor(level):
                client = scope.get("client")
                access_logger.log(
                    level,
                    "request",
                    extra={
                        "fields": {
                            "request_id": request_id,
                            "user_id": ctx.user_id,
                            "method": method,
                            "path": scope["path"],
                            "route": route,
                            "status": status_code,
                            "duration_ms": round(duration * 1000, 2),
                            "db_queries": ctx.db_queries,
                            "db_ms": round(ctx.db_seconds * 1000, 2),
                            "client_ip": client[0] if client else None,
                        }
                    },
                )
            context.unbind(token)
