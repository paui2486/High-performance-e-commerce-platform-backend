"""
分散式追蹤（OpenTelemetry）。

一個請求經過 nginx → app → PgBouncer / PostgreSQL / Redis，秒殺還會再經過 Redis Stream → worker。
metrics 告訴你「p99 變慢了」，log 告訴你「這個請求出錯了」，trace 告訴你「這 800 毫秒花在哪裡」：
每一條 SQL、每一次 Redis 呼叫都是一個 span，依呼叫關係排成時間軸。

資料流：app / worker / expirer ──OTLP gRPC──> Alloy（tail sampling）──> Tempo <── Grafana
        app 的 JSON log 帶 trace_id，Grafana 的 Loki 資料來源可以從一行 log 直接跳到對應的 trace。

span 從哪裡來（本專案自己的輕量 instrumentation，不用 opentelemetry-instrumentation-* 套件）：
- HTTP：ObservabilityMiddleware 每個請求一個 server span（名稱是路由樣板，例如 POST /api/v1/orders/{order_id}）
- SQL：SQLAlchemy cursor event，每條 SQL 一個 client span（SQL 樣板，不含參數值）
- Redis：redis.asyncio 的 execute_command / Pipeline.execute，每個指令（含 Lua EVALSHA）/ pipeline 一個 span
為什麼不用官方的 FastAPI / SQLAlchemy / redis instrumentation：實測在本專案（app CPU 是瓶頸）
即使只取樣 10%，吞吐量仍降 20%：它們對「不取樣」的請求也照樣組 attribute、解析 URL / SQL、
重新比對一次路由。這裡的寫法先檢查父 span 有沒有在記錄，沒有就直接呼叫原函式，
不取樣的請求只多一次 sampler 判斷（報告 §7.24）。

取樣（TRACING_SAMPLE_RATIO）：
- 在 trace 的起點（請求進來、worker 一批）決定是否記錄；SQL / Redis span 只在父 span 記錄中時建立，
  一個 trace 不會只記一半。
- Alloy 再做 tail sampling（看完整個 trace 才決定）：錯誤與慢請求全留，其餘按比例保留，
  見 docker/observability/alloy/config.alloy。
"""
import logging
import os
import socket
from typing import Iterable, Optional, Sequence

from opentelemetry import propagate, trace
from opentelemetry.sdk.trace.sampling import (
    Decision,
    ParentBased,
    Sampler,
    SamplingResult,
    TraceIdRatioBased,
)
from opentelemetry.trace import Link, SpanKind, Status, StatusCode

logger = logging.getLogger(__name__)

_tracer_provider = None
# ProxyTracer：setup_tracing 之前是 no-op，之後自動轉給真正的 tracer provider
tracer = trace.get_tracer("app")

_MAX_STATEMENT = 2048


class DropOrphanClientSpans(Sampler):
    """沒有父 span 的 CLIENT span 不記錄（保險：本專案的 SQL / Redis span 本來就只在有父 span 時建立）。"""

    def __init__(self, delegate: Sampler):
        self._delegate = delegate

    def should_sample(self, parent_context, trace_id, name, kind=None, attributes=None, links=None,
                      trace_state=None) -> SamplingResult:
        if kind == SpanKind.CLIENT and not trace.get_current_span(parent_context).get_span_context().is_valid:
            return SamplingResult(Decision.DROP)
        return self._delegate.should_sample(parent_context, trace_id, name, kind, attributes, links, trace_state)

    def get_description(self) -> str:
        return f"DropOrphanClientSpans{{{self._delegate.get_description()}}}"


def make_sampler(ratio: float) -> Sampler:
    return DropOrphanClientSpans(ParentBased(TraceIdRatioBased(max(0.0, min(1.0, ratio)))))


def setup_tracing(service_name: str, engines: Sequence = (), settings=None) -> bool:
    """
    初始化 tracer provider 與 SQL / Redis instrumentation。TRACING_ENABLED=false 時什麼都不做（回傳 False），
    此時 tracer 是 no-op，建立 span 的呼叫幾乎沒有成本。
    每個 process 各呼叫一次（uvicorn 的每個 worker 是獨立 process，匯出執行緒不能跨 fork 共用）。
    HTTP server span 由 ObservabilityMiddleware 建立，不需要另外掛。
    """
    global _tracer_provider
    if settings is None:
        from app.config import get_settings
        settings = get_settings()
    if not settings.TRACING_ENABLED or _tracer_provider is not None:
        return _tracer_provider is not None

    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create({
        "service.name": service_name,
        "service.namespace": "ecommerce",
        "service.version": settings.APP_VERSION,
        "service.instance.id": f"{os.environ.get('HOSTNAME') or socket.gethostname()}-{os.getpid()}",
        "deployment.environment.name": settings.ENVIRONMENT,
    })
    provider = TracerProvider(resource=resource, sampler=make_sampler(settings.TRACING_SAMPLE_RATIO))
    exporter = OTLPSpanExporter(endpoint=settings.TRACING_OTLP_ENDPOINT, insecure=True,
                                timeout=settings.TRACING_EXPORT_TIMEOUT_SECONDS)
    # 預設每 5 秒送一次、佇列 2,048：滿載時每秒上萬個 span，佇列會滿而丟 span。
    # 改成每秒送、佇列 16,384；collector 停機時多出來的直接丟棄（不阻塞請求）。
    provider.add_span_processor(BatchSpanProcessor(
        exporter,
        max_queue_size=settings.TRACING_MAX_QUEUE_SIZE,
        schedule_delay_millis=1000,
        max_export_batch_size=2048,
        export_timeout_millis=settings.TRACING_EXPORT_TIMEOUT_SECONDS * 1000,
    ))
    trace.set_tracer_provider(provider)
    _tracer_provider = provider

    for engine in engines:
        if engine is not None:
            instrument_sqlalchemy(engine.sync_engine, tracer)
    instrument_redis(tracer)
    logger.info("tracing enabled", extra={"fields": {
        "service": service_name, "endpoint": settings.TRACING_OTLP_ENDPOINT,
        "sample_ratio": settings.TRACING_SAMPLE_RATIO}})
    return True


def shutdown_tracing() -> None:
    """送出佇列中剩下的 span（程序結束前呼叫）。"""
    global _tracer_provider
    if _tracer_provider is not None:
        try:
            _tracer_provider.shutdown()
        except Exception:      # 結束時 collector 連不上：不影響關閉流程
            logger.warning("tracing shutdown failed", exc_info=True)
        _tracer_provider = None


def get_tracer(name: str):
    return trace.get_tracer(name)


def current_ids() -> Optional[tuple]:
    """目前 span 的 (trace_id, span_id)（hex）；沒有記錄中的 span 時回傳 None。"""
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid or not ctx.trace_flags.sampled:
        return None
    return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")


def _error(span, exc: BaseException) -> None:
    span.record_exception(exc)
    span.set_status(Status(StatusCode.ERROR, type(exc).__name__))


# ---- SQL ------------------------------------------------------------------------------------

_SQL_SPAN_KEY = "_otel_span"


def instrument_sqlalchemy(sync_engine, tracer_) -> None:
    """每條 SQL 一個 client span。父 span 沒在記錄（不取樣的請求、背景工作）時只多一次判斷。"""
    from sqlalchemy import event

    url = sync_engine.url
    base_attrs = {"db.system.name": "postgresql", "db.namespace": url.database or "",
                  "server.address": url.host or "", "server.port": url.port or 5432}

    @event.listens_for(sync_engine, "before_cursor_execute")
    def _before(conn, cursor, statement, parameters, exec_context, executemany):
        if not trace.get_current_span().is_recording():
            return
        op = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else "SQL"
        span = tracer_.start_span(op, kind=SpanKind.CLIENT, attributes={
            **base_attrs, "db.operation.name": op, "db.query.text": statement[:_MAX_STATEMENT]})
        conn.info[_SQL_SPAN_KEY] = span

    @event.listens_for(sync_engine, "after_cursor_execute")
    def _after(conn, cursor, statement, parameters, exec_context, executemany):
        span = conn.info.pop(_SQL_SPAN_KEY, None)
        if span is not None:
            if cursor is not None and getattr(cursor, "rowcount", -1) not in (None, -1):
                span.set_attribute("db.response.returned_rows", cursor.rowcount)
            span.end()

    @event.listens_for(sync_engine, "handle_error")
    def _on_error(exception_context):
        conn = exception_context.connection
        span = conn.info.pop(_SQL_SPAN_KEY, None) if conn is not None else None
        if span is not None:
            _error(span, exception_context.original_exception)
            span.end()


# ---- Redis ----------------------------------------------------------------------------------

_redis_patched = False


def _redis_attrs(client) -> dict:
    pool = client.connection_pool
    kw = pool.connection_kwargs
    # Sentinel 模式沒有固定的 host，記錄最近一次查到的主節點
    host, port = getattr(pool, "master_address", None) or (kw.get("host", ""), kw.get("port", 6379))
    return {"db.system.name": "redis", "server.address": host, "server.port": port}


def instrument_redis(tracer_) -> None:
    """
    redis.asyncio 的每個指令 / pipeline 一個 client span（子類別如 BreakerRedis 透過 super() 也會經過）。
    只記指令名稱，不記 key 與值（可能含 token、個資）。
    """
    global _redis_patched
    if _redis_patched:
        return
    from redis.asyncio.client import Pipeline, Redis

    orig_cmd = Redis.execute_command
    orig_pipe = Pipeline.execute

    async def execute_command(self, *args, **options):
        if not trace.get_current_span().is_recording():
            return await orig_cmd(self, *args, **options)
        name = str(args[0]).upper() if args else "REDIS"
        span = tracer_.start_span(name, kind=SpanKind.CLIENT,
                                  attributes={**_redis_attrs(self), "db.operation.name": name})
        try:
            return await orig_cmd(self, *args, **options)
        except BaseException as exc:
            _error(span, exc)
            raise
        finally:
            span.end()

    async def execute(self, raise_on_error: bool = True):
        if not trace.get_current_span().is_recording() or not self.command_stack:
            return await orig_pipe(self, raise_on_error)
        names = []
        for cmd in self.command_stack:
            n = str(cmd[0][0]).upper()
            if n not in names:
                names.append(n)
        name = " ".join(names[:5]) + (" …" if len(names) > 5 else "")
        span = tracer_.start_span(name, kind=SpanKind.CLIENT, attributes={
            **_redis_attrs(self), "db.operation.name": "PIPELINE",
            "db.operation.batch.size": len(self.command_stack)})
        try:
            return await orig_pipe(self, raise_on_error)
        except BaseException as exc:
            _error(span, exc)
            raise
        finally:
            span.end()

    Redis.execute_command = execute_command
    Pipeline.execute = execute
    _redis_patched = True


# ---- 跨程序傳遞（秒殺：API → Redis Stream → worker）-----------------------------------------

def inject_traceparent() -> str:
    """目前 trace 的 W3C traceparent（沒有記錄中的 span 時回傳空字串），寫進 stream entry。"""
    if current_ids() is None:
        return ""
    carrier: dict = {}
    propagate.inject(carrier)
    return carrier.get("traceparent", "")


def links_from_traceparents(values: Iterable[str], limit: int = 128) -> list:
    """
    worker 的一批同時處理數百個搶購，每個搶購屬於不同的 API trace，一個 span 不能有多個父 span。
    OpenTelemetry 的做法是 span link：批次 span 連到每個搶購的 trace（Tempo 可從任一邊跳到另一邊）。
    """
    links = []
    for tp in values:
        if not tp:
            continue
        ctx = trace.get_current_span(propagate.extract({"traceparent": tp})).get_span_context()
        if ctx.is_valid:
            links.append(Link(ctx))
            if len(links) >= limit:
                break
    return links
