"""每個請求的 context，透過 contextvars 在 middleware、dependency 與 SQLAlchemy event 之間共享。"""
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Optional


@dataclass
class RequestContext:
    request_id: str
    user_id: Optional[int] = None
    db_queries: int = 0
    db_seconds: float = 0.0


# 存放可變物件：即使某段程式在複製出來的 context 中執行（例如 anyio task group），
# 拿到的仍是同一個物件，寫入的統計不會遺失。
_request_ctx: ContextVar[Optional[RequestContext]] = ContextVar("request_ctx", default=None)


def current() -> Optional[RequestContext]:
    return _request_ctx.get()


def bind(ctx: RequestContext):
    return _request_ctx.set(ctx)


def unbind(token) -> None:
    _request_ctx.reset(token)


def set_user_id(user_id: int) -> None:
    ctx = _request_ctx.get()
    if ctx is not None:
        ctx.user_id = user_id
