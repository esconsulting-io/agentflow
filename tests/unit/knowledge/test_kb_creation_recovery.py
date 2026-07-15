from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from framework.knowledge import creation
from framework.workers import scheduled_job_handlers

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.asyncio]


async def test_recovery_handler_is_schema_safe_while_feature_is_off(monkeypatch) -> None:
    recover = AsyncMock()
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: False)
    monkeypatch.setattr(creation, "recover_creation_operations", recover)

    result = await scheduled_job_handlers.handle_kb_creation_recovery("tenant-1", {})

    assert result == {"recovered": 0, "cleaned": 0, "expired": 0, "escalated": 0}
    recover.assert_not_awaited()


async def test_recovery_handler_reports_durable_scan_outcomes(monkeypatch) -> None:
    expected = {"recovered": 2, "cleaned": 1, "expired": 3, "escalated": 1}
    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)
    recover = AsyncMock(return_value=expected)
    monkeypatch.setattr(creation, "recover_creation_operations", recover)

    result = await scheduled_job_handlers.handle_kb_creation_recovery("tenant-1", {})

    assert result == expected
    recover.assert_awaited_once_with("tenant-1")
