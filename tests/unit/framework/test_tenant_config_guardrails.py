"""Strict catalog ownership checks that do not require a database."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from framework.services import tenant_config_service

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _CatalogDB:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows

    async def list_active_db_guardrails(self) -> list[dict[str, object]]:
        return self.rows


@pytest.mark.parametrize(
    ("definitions", "rows", "message"),
    [
        ({"pii_detection": object()}, [], "Missing guardrail catalog rows"),
        ({}, [{"slug": "orphan_guardrail"}], "Unknown guardrail catalog rows"),
    ],
)
@pytest.mark.asyncio
async def test_settings_read_rejects_catalog_registry_drift(
    monkeypatch: pytest.MonkeyPatch,
    definitions: dict[str, object],
    rows: list[dict[str, object]],
    message: str,
) -> None:
    monkeypatch.setattr(tenant_config_service, "_guardrail_definitions_by_slug", lambda: definitions)
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=_CatalogDB(rows)))

    with pytest.raises(RuntimeError, match=message):
        await tenant_config_service.get_guardrail_settings()
