import json
import logging

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.observability import context
from app.observability.log import JsonFormatter
from app.observability.metrics import DB_QUERIES, DB_QUERY_SECONDS, HTTP_REQUESTS
from app.observability.middleware import ObservabilityMiddleware


def make_app():
    app = FastAPI()
    app.add_middleware(ObservabilityMiddleware, access_log=True, slow_request_ms=500)

    @app.get("/t/items/{item_id}")
    async def item(item_id: int):
        ctx = context.current()
        ctx.db_queries += 3          # 模擬 SQLAlchemy event 的累計
        ctx.db_seconds += 0.002
        return {"id": item_id, "request_id": ctx.request_id}

    @app.get("/t/boom")
    async def boom():
        raise RuntimeError("boom")

    @app.get("/t/forbidden")
    async def forbidden():
        raise HTTPException(status_code=403)

    return app


def count(method, route, status):
    return HTTP_REQUESTS.labels(method, route, status)._value.get()


@pytest.mark.asyncio
async def test_request_id_is_propagated_from_header():
    async with AsyncClient(transport=ASGITransport(app=make_app()), base_url="http://t") as c:
        r = await c.get("/t/items/1", headers={"X-Request-ID": "abc-123"})
    assert r.headers["x-request-id"] == "abc-123"
    assert r.json()["request_id"] == "abc-123"


@pytest.mark.asyncio
@pytest.mark.parametrize("header", [None, "bad id with spaces", "x" * 65, '{"inject":1}'])
async def test_request_id_generated_when_missing_or_invalid(header):
    headers = {"X-Request-ID": header} if header else {}
    async with AsyncClient(transport=ASGITransport(app=make_app()), base_url="http://t") as c:
        r = await c.get("/t/items/1", headers=headers)
    rid = r.headers["x-request-id"]
    assert rid != header and len(rid) == 32


@pytest.mark.asyncio
async def test_metrics_use_route_template_not_raw_path():
    route = "/t/items/{item_id}"
    before = count("GET", route, "200")
    q_before = DB_QUERIES.labels(route)._value.get()
    s_before = DB_QUERY_SECONDS.labels(route)._value.get()
    async with AsyncClient(transport=ASGITransport(app=make_app()), base_url="http://t") as c:
        for i in range(3):
            await c.get(f"/t/items/{i}")
    assert count("GET", route, "200") == before + 3
    assert DB_QUERIES.labels(route)._value.get() == q_before + 9
    assert DB_QUERY_SECONDS.labels(route)._value.get() == pytest.approx(s_before + 0.006)


@pytest.mark.asyncio
async def test_unknown_paths_share_one_label():
    before = count("GET", "unmatched", "404")
    async with AsyncClient(transport=ASGITransport(app=make_app()), base_url="http://t") as c:
        await c.get("/wp-admin.php")
        await c.get("/.env")
    assert count("GET", "unmatched", "404") == before + 2


@pytest.mark.asyncio
async def test_unhandled_exception_returns_500_with_request_id_and_logs_stack(caplog):
    before = count("GET", "/t/boom", "500")
    async with AsyncClient(transport=ASGITransport(app=make_app()), base_url="http://t") as c:
        with caplog.at_level(logging.INFO):
            r = await c.get("/t/boom", headers={"X-Request-ID": "rid-boom"})
    assert r.status_code == 500
    assert r.headers["x-request-id"] == "rid-boom"
    assert r.json() == {"detail": "Internal server error", "error": "Something went wrong", "request_id": "rid-boom"}
    assert count("GET", "/t/boom", "500") == before + 1
    err = [rec for rec in caplog.records if rec.name == "app.error"][-1]
    assert err.exc_info and isinstance(err.exc_info[1], RuntimeError)
    access = [rec for rec in caplog.records if rec.name == "app.access"][-1]
    assert access.levelno == logging.ERROR and access.fields["status"] == 500


@pytest.mark.asyncio
async def test_error_log_carries_request_id_at_emit_time():
    """log 在 request context 內輸出，JSON 行帶有 request_id。"""
    lines = []

    class Capture(logging.Handler):
        def emit(self, record):
            lines.append(json.loads(JsonFormatter().format(record)))

    handler = Capture()
    logging.getLogger("app.error").addHandler(handler)
    try:
        async with AsyncClient(transport=ASGITransport(app=make_app()), base_url="http://t") as c:
            await c.get("/t/boom", headers={"X-Request-ID": "rid-emit"})
    finally:
        logging.getLogger("app.error").removeHandler(handler)
    assert lines and lines[-1]["request_id"] == "rid-emit" and "RuntimeError: boom" in lines[-1]["exc"]


@pytest.mark.asyncio
async def test_access_log_fields(caplog):
    async with AsyncClient(transport=ASGITransport(app=make_app()), base_url="http://t") as c:
        with caplog.at_level(logging.INFO, logger="app.access"):
            await c.get("/t/forbidden", headers={"X-Request-ID": "rid-1"})
    rec = [r for r in caplog.records if r.name == "app.access"][-1]
    assert rec.levelno == logging.INFO
    assert rec.fields["route"] == "/t/forbidden" and rec.fields["status"] == 403
    line = json.loads(JsonFormatter().format(rec))
    assert line["request_id"] == "rid-1" and line["status"] == 403 and "duration_ms" in line


@pytest.mark.asyncio
async def test_slow_requests_logged_as_warning_even_without_access_log(caplog):
    app = FastAPI()
    app.add_middleware(ObservabilityMiddleware, access_log=False, slow_request_ms=0)

    @app.get("/slow")
    async def slow():
        return {}

    @app.get("/fast")
    async def fast():
        return {}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        with caplog.at_level(logging.INFO, logger="app.access"):
            await c.get("/slow")
    assert [r.levelno for r in caplog.records if r.name == "app.access"] == [logging.WARNING]


def test_json_formatter_outside_request_has_no_request_id():
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "hello %s", ("world",), None)
    line = json.loads(JsonFormatter().format(rec))
    assert line["msg"] == "hello world" and "request_id" not in line


@pytest.mark.asyncio
async def test_real_app_metrics_endpoint_and_pool_timeout_handler():
    from app.main import app

    @app.get("/__test_pool_timeout", include_in_schema=False)
    async def pool_timeout():
        raise PoolTimeoutError("QueuePool limit reached")

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.get("/__test_pool_timeout")
            assert r.status_code == 503 and r.headers["retry-after"] == "1"
            m = await c.get("/metrics")
        assert m.status_code == 200
        assert "db_pool_timeouts_total" in m.text
        assert 'http_requests_total{method="GET",route="/__test_pool_timeout",status="503"}' in m.text
    finally:
        app.router.routes = [r for r in app.router.routes if getattr(r, "path", "") != "/__test_pool_timeout"]


@pytest.mark.asyncio
async def test_real_app_labels_every_api_route_with_its_full_path(client):
    """include_router 的路由必須以完整樣板記錄，否則所有 API 都會變成 unknown，面板與告警無聲失效。"""
    from fastapi.routing import iter_route_contexts
    from app.main import app
    from app.observability.middleware import ObservabilityMiddleware
    paths = set(ObservabilityMiddleware._build_route_map(app).values())
    assert {r.path for r in iter_route_contexts(app.routes) if (r.path or "").startswith("/api/")} <= paths
    assert {"/api/v1/products/{product_id}", "/api/v1/auth/me", "/api/v1/admin/users/{user_id}"} <= paths

    before = count("GET", "/api/v1/auth/me", "401")
    r = await client.get("/api/v1/auth/me")          # 沒有帶 token
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    assert count("GET", "/api/v1/auth/me", "401") == before + 1


def test_builtin_fastapi_telemetry_is_disabled():
    """HTTP span / 指標由 ObservabilityMiddleware 產生，內建的會重複。"""
    from app.main import app
    from opentelemetry.sdk.trace import TracerProvider
    from unittest.mock import patch
    with patch("fastapi.telemetry._asgi.trace.get_tracer_provider", return_value=TracerProvider()):
        assert app._native_telemetry.enabled() is False
