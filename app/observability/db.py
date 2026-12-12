"""SQLAlchemy event：每個請求的 SQL 次數 / 耗時，以及連線池使用中的連線數。"""
import time

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from app.observability import context
from app.observability.metrics import DB_POOL_IN_USE

_START_KEY = "_obs_query_start"


def instrument_engine(engine: AsyncEngine, pool: str = "primary") -> None:
    sync_engine = engine.sync_engine

    @event.listens_for(sync_engine, "before_cursor_execute")
    def _before(conn, cursor, statement, parameters, exec_context, executemany):
        conn.info[_START_KEY] = time.perf_counter()

    @event.listens_for(sync_engine, "after_cursor_execute")
    def _after(conn, cursor, statement, parameters, exec_context, executemany):
        started = conn.info.pop(_START_KEY, None)
        ctx = context.current()
        if ctx is not None and started is not None:
            ctx.db_queries += 1
            ctx.db_seconds += time.perf_counter() - started

    # 主庫的唯讀 engine 只是同一個 engine 的 execution_options 版本，共用同一個 pool，只需掛一次；
    # 副本是另一個 engine / pool，另外掛（pool="replica"）
    in_use = DB_POOL_IN_USE.labels(pool)

    @event.listens_for(sync_engine.pool, "checkout")
    def _checkout(dbapi_conn, record, proxy):
        in_use.inc()

    @event.listens_for(sync_engine.pool, "checkin")
    def _checkin(dbapi_conn, record):
        in_use.dec()
