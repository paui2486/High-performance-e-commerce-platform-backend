"""啟動時抽查資料庫層設定（migration 0006 / 0007）：漏跑時要在 log 留下警告，但不阻擋啟動。"""
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import main


def _session_returning(values: dict):
    async def execute(stmt):
        result = MagicMock()
        result.scalar.return_value = values[str(stmt).split()[-1]]
        return result

    session = MagicMock()
    session.execute = execute
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


@pytest.mark.asyncio
async def test_no_warning_when_settings_applied(caplog):
    with patch.object(main, "ReadSessionLocal", return_value=_session_returning(
            {"plan_cache_mode": "force_custom_plan", "jit": "off"})):
        with caplog.at_level(logging.WARNING, logger="app"):
            await main._check_database_settings()
    assert not caplog.records


@pytest.mark.asyncio
async def test_warns_when_jit_still_on(caplog):
    with patch.object(main, "ReadSessionLocal", return_value=_session_returning(
            {"plan_cache_mode": "force_custom_plan", "jit": "on"})):
        with caplog.at_level(logging.WARNING, logger="app"):
            await main._check_database_settings()
    assert len(caplog.records) == 1
    assert "jit" in caplog.records[0].getMessage() and "0007" in caplog.records[0].getMessage()


@pytest.mark.asyncio
async def test_database_unreachable_does_not_block_startup(caplog):
    session = MagicMock()
    session.__aenter__ = AsyncMock(side_effect=OSError("connection refused"))
    session.__aexit__ = AsyncMock(return_value=False)
    with patch.object(main, "ReadSessionLocal", return_value=session):
        with caplog.at_level(logging.WARNING, logger="app"):
            await main._check_database_settings()
    assert "Could not check" in caplog.records[0].getMessage()
