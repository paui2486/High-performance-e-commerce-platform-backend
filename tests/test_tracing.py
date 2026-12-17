"""Tracing：取樣規則、log 帶 trace_id、X-Trace-Id、秒殺 stream 的 traceparent 傳遞。"""
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import Decision
from opentelemetry.trace import SpanKind

from app.observability import tracing
from app.observability.log import JsonFormatter
from app.observability.middleware import ObservabilityMiddleware


@pytest.fixture
def tracer():
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=tracing.make_sampler(1.0))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    t = provider.get_tracer("test")
    t.exporter = exporter
    return t


def _decide(sampler, kind, parent_ctx=None):
    return sampler.should_sample(parent_ctx, 0x1234, "x", kind).decision


def test_sampler_drops_orphan_client_spans():
    s = tracing.make_sampler(1.0)
    assert _decide(s, SpanKind.CLIENT) == Decision.DROP           # 不屬於任何請求的 SQL / Redis
    assert _decide(s, SpanKind.SERVER) == Decision.RECORD_AND_SAMPLE
    assert _decide(s, SpanKind.CONSUMER) == Decision.RECORD_AND_SAMPLE
    assert _decide(tracing.make_sampler(0.0), SpanKind.SERVER) == Decision.DROP


def test_sampler_children_follow_parent(tracer):
    with tracer.start_as_current_span("req", kind=SpanKind.SERVER):
        with tracer.start_as_current_span("SELECT", kind=SpanKind.CLIENT) as child:
            assert child.is_recording()
    names = [s.name for s in tracer.exporter.get_finished_spans()]
    assert names == ["SELECT", "req"]


def test_unsampled_root_unsampled_children():
    provider = TracerProvider(sampler=tracing.make_sampler(0.0))
    t = provider.get_tracer("t")
    with t.start_as_current_span("req", kind=SpanKind.SERVER) as root:
        assert not root.is_recording()
        with t.start_as_current_span("SELECT", kind=SpanKind.CLIENT) as child:
            assert not child.is_recording()
        assert tracing.current_ids() is None                      # log 不帶指向不存在 trace 的 id
        assert tracing.inject_traceparent() == ""


def _format(msg="hello"):
    rec = logging.LogRecord("app.test", logging.WARNING, __file__, 1, msg, None, None)
    return json.loads(JsonFormatter().format(rec))


def test_log_has_trace_id_inside_span(tracer):
    assert "trace_id" not in _format()
    with tracer.start_as_current_span("req", kind=SpanKind.SERVER) as span:
        data = _format()
    ctx = span.get_span_context()
    assert data["trace_id"] == format(ctx.trace_id, "032x")
    assert data["span_id"] == format(ctx.span_id, "016x")


def test_traceparent_roundtrip_to_links(tracer):
    with tracer.start_as_current_span("purchase", kind=SpanKind.SERVER) as span:
        tp = tracing.inject_traceparent()
    assert tp.startswith("00-") and format(span.get_span_context().trace_id, "032x") in tp
    links = tracing.links_from_traceparents([tp, "", "garbage", tp], limit=10)
    assert [l.context.trace_id for l in links] == [span.get_span_context().trace_id] * 2
    assert len(tracing.links_from_traceparents([tp] * 5, limit=3)) == 3


def test_setup_tracing_disabled_is_noop():
    settings = SimpleNamespace(TRACING_ENABLED=False)
    assert tracing.setup_tracing("x", settings=settings) is False
    assert tracing._tracer_provider is None


# ---- middleware：server span -----------------------------------------------------

async def _call(mw_app, path="/x", headers=()):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(m):
        sent.append(m)
    await mw_app({"type": "http", "path": path, "method": "GET", "headers": list(headers),
                  "client": ("1.2.3.4", 1)}, receive, send)
    return dict(sent[0]["headers"]), sent[0]["status"]


def _app(status=200, check=None):
    async def app(scope, receive, send):
        if check:
            check()
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b""})
    return app


async def _boom(scope, receive, send):
    raise ValueError("boom")


@pytest.mark.asyncio
async def test_middleware_creates_server_span(tracer):
    inside = {}
    headers, _ = await _call(ObservabilityMiddleware(
        _app(check=lambda: inside.setdefault("span", trace.get_current_span())), tracer=tracer))
    (span,) = tracer.exporter.get_finished_spans()
    assert span.kind == SpanKind.SERVER and span.name == "GET"        # 未匹配路由：不放 path（避免高基數）
    assert inside["span"].get_span_context().span_id == span.context.span_id   # 下游看得到這個 span
    assert headers[b"x-trace-id"] == format(span.context.trace_id, "032x").encode()
    assert span.attributes["http.request_id"] == headers[b"x-request-id"].decode()
    assert span.attributes["http.response.status_code"] == 200
    assert trace.get_current_span() is trace.INVALID_SPAN                  # 請求結束後 detach


@pytest.mark.asyncio
async def test_middleware_continues_upstream_trace(tracer):
    tp = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
    await _call(ObservabilityMiddleware(_app(), tracer=tracer), headers=[(b"traceparent", tp.encode())])
    (span,) = tracer.exporter.get_finished_spans()
    assert format(span.context.trace_id, "032x") == "0af7651916cd43dd8448eb211c80319c"
    assert format(span.parent.span_id, "016x") == "b7ad6b7169203331"


@pytest.mark.asyncio
async def test_middleware_skips_health_and_unsampled(tracer):
    headers, _ = await _call(ObservabilityMiddleware(_app(), tracer=tracer), path="/health")
    assert b"x-trace-id" not in headers and tracer.exporter.get_finished_spans() == ()
    t0 = TracerProvider(sampler=tracing.make_sampler(0.0)).get_tracer("t")
    seen = {}
    headers, _ = await _call(ObservabilityMiddleware(
        _app(check=lambda: seen.setdefault("rec", trace.get_current_span().is_recording())), tracer=t0))
    assert b"x-trace-id" not in headers and seen["rec"] is False


@pytest.mark.asyncio
async def test_middleware_without_tracing_has_no_trace_header():
    headers, _ = await _call(ObservabilityMiddleware(_app()))           # 全域 tracer 未設定：no-op
    assert b"x-trace-id" not in headers and b"x-request-id" in headers


@pytest.mark.asyncio
async def test_middleware_marks_errors(tracer):
    headers, status_code = await _call(ObservabilityMiddleware(_boom, tracer=tracer))
    assert status_code == 500 and b"x-trace-id" in headers
    await _call(ObservabilityMiddleware(_app(status=503), tracer=tracer))
    boom, s503 = tracer.exporter.get_finished_spans()
    assert boom.status.status_code == trace.StatusCode.ERROR and [e.name for e in boom.events] == ["exception"]
    assert s503.status.status_code == trace.StatusCode.ERROR


def test_middleware_route_template_as_span_name(tracer):
    mw = ObservabilityMiddleware(_app(), tracer=tracer)
    mw._route_label = lambda scope: "/api/v1/orders/{order_id}"
    import asyncio
    asyncio.run(_call(mw))
    (span,) = tracer.exporter.get_finished_spans()
    assert span.name == "GET /api/v1/orders/{order_id}"
    assert span.attributes["http.route"] == "/api/v1/orders/{order_id}"


# ---- SQL / Redis span ---------------------------------------------------------------

def test_sqlalchemy_spans_only_under_recording_parent(tracer):
    from sqlalchemy import create_engine, text
    engine = create_engine("sqlite://")
    tracing.instrument_sqlalchemy(engine, tracer)
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))                              # 不屬於任何請求：不建立
        with tracer.start_as_current_span("req", kind=SpanKind.SERVER):
            conn.execute(text("select 2"))
            with pytest.raises(Exception):
                conn.execute(text("SELECT * FROM missing_table"))
    spans = tracer.exporter.get_finished_spans()
    assert [s.name for s in spans] == ["SELECT", "SELECT", "req"]
    ok, bad = spans[0], spans[1]
    assert ok.kind == SpanKind.CLIENT and ok.attributes["db.query.text"] == "select 2"
    assert ok.parent.span_id == spans[2].context.span_id
    assert bad.status.status_code == trace.StatusCode.ERROR


@pytest.mark.asyncio
async def test_redis_spans(tracer):
    from redis.asyncio.client import Pipeline, Redis
    saved = (Redis.execute_command, Pipeline.execute, tracing._redis_patched)

    async def fake_cmd(self, *args, **kw):
        if args[0] == "BAD":
            raise RuntimeError("x")
        return "ok"

    async def fake_exec(self, raise_on_error=True):
        return ["ok"]
    try:
        Redis.execute_command, Pipeline.execute, tracing._redis_patched = fake_cmd, fake_exec, False
        tracing.instrument_redis(tracer)
        client = SimpleNamespace(connection_pool=SimpleNamespace(connection_kwargs={"host": "redis", "port": 6379}))
        assert await Redis.execute_command(client, "GET", "k") == "ok"    # 無父 span：不建立
        with tracer.start_as_current_span("req", kind=SpanKind.SERVER):
            await Redis.execute_command(client, "get", "secret-key")
            with pytest.raises(RuntimeError):
                await Redis.execute_command(client, "BAD")
            pipe = SimpleNamespace(connection_pool=client.connection_pool,
                                   command_stack=[(("SET", "a", 1), {}), (("SET", "b", 2), {}), (("XACK", "s"), {})])
            assert await Pipeline.execute(pipe) == ["ok"]
        get, bad, p, _ = tracer.exporter.get_finished_spans()
        assert get.name == "GET" and "secret-key" not in str(dict(get.attributes))   # 不記 key
        assert bad.status.status_code == trace.StatusCode.ERROR
        assert p.name == "SET XACK" and p.attributes["db.operation.batch.size"] == 3
    finally:
        Redis.execute_command, Pipeline.execute, tracing._redis_patched = saved


# ---- 秒殺 ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_flash_purchase_writes_traceparent_to_stream(tracer):
    from app.schemas.flash_sale import FlashPurchase
    from app.services import flash_sale as fs
    fs._sold_out_until.clear()
    script = AsyncMock(return_value=[1, 5])
    with patch.object(fs, "_purchase_script", script):
        await fs.flash_sale_service.purchase(1, 7, FlashPurchase(shipping_address="a"))    # 無 trace
        with tracer.start_as_current_span("POST purchase", kind=SpanKind.SERVER) as span:
            rid = await fs.flash_sale_service.purchase(1, 8, FlashPurchase(shipping_address="a"))
    assert script.await_args_list[0].kwargs["args"][6] == ""
    tp = script.await_args_list[1].kwargs["args"][6]
    assert format(span.get_span_context().trace_id, "032x") in tp
    assert span.attributes["flash_sale.reservation_id"] == rid
    assert "'tp', ARGV[7]" in fs.PURCHASE_LUA
