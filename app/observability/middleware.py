"""
純 ASGI middleware（不用 Starlette 的 BaseHTTPMiddleware：後者每個請求多開一個 task 與記憶體 stream，
實測有明顯額外開銷，且會讓 contextvars 在 endpoint 內的修改傳不回來）。

每個請求：
1. 取 nginx 傳來的 X-Request-ID（沒有就自己產生），寫回回應 header
2. 記錄 http_requests_total / http_request_duration_seconds / in-progress
3. 記錄該路由的 SQL 次數與耗時
4. 寫一行 JSON access log；超過 SLOW_REQUEST_MS 或 5xx 以 WARNING / ERROR 等級輸出
5. 啟用 tracing 時建立 server span（app/observability/tracing.py）：接續上游的 traceparent，
   名稱是路由樣板；記錄中的 trace 回應帶 X-Trace-Id，例外與 5xx 標成錯誤。
   不取樣的請求不 attach context：其中的 SQL / Redis 看到「父 span 沒在記錄」就不建立 span
"""
import json
import logging
import re
import time
import uuid

from fastapi.routing import iter_route_contexts
from opentelemetry import context as otel_context
from opentelemetry import propagate, trace
from opentelemetry.trace import SpanKind, Status, StatusCode

from app.db_errors import is_db_unavailable
from app.observability import context
from app.observability.tracing import tracer as _default_tracer
from app.observability.metrics import (
    DB_QUERIES,
    DB_QUERY_SECONDS,
    DB_UNAVAILABLE,
    HTTP_IN_PROGRESS,
    HTTP_LATENCY,
    HTTP_REQUESTS,
)

access_logger = logging.getLogger("app.access")
error_logger = logging.getLogger("app.error")

_REQUEST_ID_HEADER = b"x-request-id"
_TRACE_ID_HEADER = b"x-trace-id"
_TRACEPARENT_HEADER = b"traceparent"
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")
# 不計入 metrics 與 access log 的路徑（Prometheus 每幾秒抓一次，記錄只是雜訊）
_SKIP_PATHS = frozenset({"/metrics"})
# 不追蹤的路徑（健康檢查每幾秒一次）
_NO_TRACE_PATHS = frozenset({"/health", "/ready"})


class ObservabilityMiddleware:
    def __init__(self, app, access_log: bool = False, slow_request_ms: float = 500.0, debug: bool = False,
                 tracer=None):
        self.app = app
        self.tracer = tracer or _default_tracer
        self.debug = debug
        self.access_log = access_log
        self.slow_request_s = slow_request_ms / 1000.0
        self._route_by_endpoint: dict | None = None

    @staticmethod
    def _build_route_map(app) -> dict:
        mapping = {}
        # app.routes 不會展開 include_router 的子路由，也沒有加上 prefix 的完整路徑
        for route in iter_route_contexts(getattr(app, "routes", [])):
            if route.endpoint is not None:
                mapping[route.endpoint] = route.path
        return mapping

    def _route_label(self, scope) -> str:
        # scope["route"] 是 include 之前的路由（path 沒有 /api/v1 prefix），
        # 因此以 endpoint → 完整 path 的對照表反查；路由在啟動後動態新增時重建一次。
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
        traceparent = None
        for name, value in scope["headers"]:
            if name == _REQUEST_ID_HEADER:
                candidate = value.decode("latin-1")
                if _VALID_REQUEST_ID.match(candidate):
                    request_id = candidate
            elif name == _TRACEPARENT_HEADER:
                traceparent = value.decode("latin-1")
        if request_id is None:
            request_id = uuid.uuid4().hex
        rid_header = (_REQUEST_ID_HEADER, request_id.encode("latin-1"))

        ctx = context.RequestContext(request_id=request_id)
        token = context.bind(ctx)
        method = scope["method"]
        extra_headers = [rid_header]
        otel_token = None
        if scope["path"] in _NO_TRACE_PATHS:
            span = trace.INVALID_SPAN
        else:
            parent = propagate.extract({"traceparent": traceparent}) if traceparent else None
            span = self.tracer.start_span(method, context=parent, kind=SpanKind.SERVER)
        recording = span.is_recording()
        if recording:
            client = scope.get("client")
            span.set_attributes({"http.request.method": method, "url.path": scope["path"],
                                 "http.request_id": request_id, "client.address": client[0] if client else ""})
            otel_token = otel_context.attach(trace.set_span_in_context(span))
            extra_headers.append((_TRACE_ID_HEADER, format(span.get_span_context().trace_id, "032x").encode()))
        status_code = 500
        response_started = False

        async def send_wrapper(message):
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                if recording and ctx.user_id is not None:
                    span.set_attribute("enduser.id", str(ctx.user_id))
                message["headers"] = [*message.get("headers", ()), *extra_headers]
            await send(message)

        start = time.perf_counter()
        HTTP_IN_PROGRESS.inc()
        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            # 在這裡（request context 仍有效）處理未捕捉的例外：堆疊寫進帶 request_id 的 log，
            # 並回傳帶 X-Request-ID 的 500。若交給外層的 ServerErrorMiddleware，
            # log 與回應都會失去 request_id，最需要追查的錯誤反而無法對照。
            unavailable = is_db_unavailable(exc)
            status_code = 503 if unavailable else 500
            if unavailable:
                # 主庫切換期間每個請求都會失敗，不逐筆記錄堆疊
                DB_UNAVAILABLE.inc()
                error_logger.warning("Database unavailable: %s: %s", type(exc).__name__, str(exc).split("\n")[0][:200])
            else:
                error_logger.error("Unhandled exception", exc_info=exc)
            if recording:
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            if response_started:
                raise  # 回應已開始送出，無法改寫，只能中斷連線
            if unavailable:
                body = {"detail": "Service temporarily unavailable, please retry", "request_id": request_id}
                extra_headers.append((b"retry-after", b"1"))
            else:
                body = {"detail": "Internal server error",
                        "error": str(exc) if self.debug else "Something went wrong",
                        "request_id": request_id}
            await send({
                "type": "http.response.start",
                "status": status_code,
                "headers": [(b"content-type", b"application/json"), *extra_headers],
            })
            await send({"type": "http.response.body", "body": json.dumps(body).encode()})
        finally:
            HTTP_IN_PROGRESS.dec()
            duration = time.perf_counter() - start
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
            # 最後才結束 span 並 detach：上面的 access log / 錯誤 log 仍在 span 內，帶 trace_id
            if recording:
                if route not in ("unmatched", "unknown"):
                    span.update_name(f"{method} {route}")
                    span.set_attribute("http.route", route)
                span.set_attribute("http.response.status_code", status_code)
                if status_code >= 500 and span.status.status_code is not StatusCode.ERROR:
                    span.set_status(Status(StatusCode.ERROR))
                span.end()
                otel_context.detach(otel_token)
            context.unbind(token)
