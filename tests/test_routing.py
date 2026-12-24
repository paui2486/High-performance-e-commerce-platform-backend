from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute, iter_route_contexts
from httpx import ASGITransport, AsyncClient

from app.database import WRITE_SESSION_STATE_KEY
from app.main import app as real_app
from app.routing import CommitBeforeResponseRoute


def make_app(session, events):
    async def fake_db(request: Request):
        setattr(request.state, WRITE_SESSION_STATE_KEY, session)
        yield session
        events.append("teardown")

    router = APIRouter(route_class=CommitBeforeResponseRoute)

    @router.post("/ok")
    async def ok(db=Depends(fake_db)):
        events.append("endpoint")
        return {"ok": True}

    @router.post("/raise")
    async def boom(db=Depends(fake_db)):
        raise HTTPException(status_code=409, detail="conflict")

    @router.post("/error-response")
    async def error_response(db=Depends(fake_db)):
        return JSONResponse(status_code=422, content={})

    @router.get("/no-db")
    async def no_db():
        return {"ok": True}

    app = FastAPI()
    app.include_router(router)
    return app


def make_session(events, commit_error=None):
    session = MagicMock()
    session.in_transaction.return_value = True

    async def commit():
        events.append("commit")
        if commit_error:
            raise commit_error

    session.commit = AsyncMock(side_effect=commit)
    return session


@pytest.mark.asyncio
async def test_commits_before_response_is_sent():
    events = []
    session = make_session(events)
    async with AsyncClient(transport=ASGITransport(app=make_app(session, events)), base_url="http://t") as c:
        r = await c.post("/ok")
    assert r.status_code == 200
    # commit 必須在 dependency 收尾（回應送出後才執行）之前
    assert events == ["endpoint", "commit", "teardown"]


@pytest.mark.asyncio
async def test_no_commit_when_endpoint_raises():
    events = []
    session = make_session(events)
    async with AsyncClient(transport=ASGITransport(app=make_app(session, events)), base_url="http://t") as c:
        r = await c.post("/raise")
    assert r.status_code == 409
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_no_commit_on_error_status_response():
    events = []
    session = make_session(events)
    async with AsyncClient(transport=ASGITransport(app=make_app(session, events)), base_url="http://t") as c:
        r = await c.post("/error-response")
    assert r.status_code == 422
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_commit_failure_returns_500_instead_of_fake_success():
    events = []
    session = make_session(events, commit_error=RuntimeError("connection lost"))
    app = make_app(session, events)

    @app.exception_handler(Exception)
    async def handler(request, exc):
        return JSONResponse(status_code=500, content={"detail": "Internal server error"})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        with pytest.raises(RuntimeError):
            # Starlette 的 ServerErrorMiddleware 會回 500 並重新拋出例外，
            # httpx ASGITransport 會把它往上傳：重點是 client 不會收到 200
            await c.post("/ok")
    assert "commit" in events


@pytest.mark.asyncio
async def test_endpoint_without_db_session_works():
    async with AsyncClient(transport=ASGITransport(app=make_app(MagicMock(), [])), base_url="http://t") as c:
        r = await c.get("/no-db")
    assert r.status_code == 200


def test_all_api_routes_use_commit_before_response_route():
    """新增 router 時若忘了指定 route_class，寫入將不會被 commit。"""
    api_routes = [r for r in iter_route_contexts(real_app.routes)
                  if isinstance(r.original_route, APIRoute) and r.path.startswith("/api/")]
    assert len(api_routes) > 35, "API routes not found"
    offenders = [r.path for r in api_routes if not isinstance(r.original_route, CommitBeforeResponseRoute)]
    assert offenders == []
