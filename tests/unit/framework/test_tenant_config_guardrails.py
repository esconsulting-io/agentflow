"""Strict catalog ownership checks that do not require a database."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from framework.guardrails.definitions import load_guardrail_definitions
from framework.services import tenant_config_service

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _CatalogDB:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = rows

    async def list_active_db_guardrails(self, *, session=None) -> list[dict[str, object]]:
        return self.rows


@pytest.mark.asyncio
async def test_tenant_disable_rejects_mandatory_guardrails_before_writing(monkeypatch: pytest.MonkeyPatch) -> None:
    definition = replace(
        next(item for item in load_guardrail_definitions() if item.slug == "maximum_response_length"), mandatory=True
    )
    get_database = AsyncMock()
    monkeypatch.setattr(tenant_config_service, "_guardrail_definitions_by_slug", lambda: {definition.slug: definition})
    monkeypatch.setattr(tenant_config_service, "get_current_tenant", lambda: "mandatory-test")
    monkeypatch.setattr(tenant_config_service, "get_database", get_database)
    with pytest.raises(ValueError, match="Guardrail 'maximum_response_length' is mandatory and cannot be disabled"):
        await tenant_config_service.set_guardrail_setting(
            definition.slug,
            policy=None,
            model=None,
            replacement_message=definition.default_replacement_message,
            config=definition.default_config,
            cadence=definition.cadence,
            enabled=False,
            updated_by="mandatory-test",
        )
    get_database.assert_not_awaited()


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


def test_the_tenant_scoped_caches_are_bounded() -> None:
    """Both caches are keyed by tenant, and one worker can serve any tenant.

    Unbounded, they retained one entry per tenant ever routed to the worker for
    the life of the process — a slow leak proportional to the customer list.
    """
    caches = (tenant_config_service._cache, tenant_config_service._service_tier_cache)
    for cache in caches:
        cache.clear()
    try:
        for index in range(tenant_config_service._CACHE_MAX_ENTRIES + 50):
            tenant_config_service._cache.set(f"tenant-{index}", None)
            tenant_config_service._service_tier_cache.set(f"tenant-{index}", None)

        for cache in caches:
            assert len(cache) == tenant_config_service._CACHE_MAX_ENTRIES
            assert "tenant-0" not in cache
            assert "tenant-1073" in cache
    finally:
        for cache in caches:
            cache.clear()


@pytest.mark.asyncio
async def test_catalog_availability_resolves_llm_models_before_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_database = AsyncMock()
    resolve_models = AsyncMock(side_effect=RuntimeError("model policy unavailable"))
    monkeypatch.setattr(
        tenant_config_service,
        "_guardrail_definitions_by_slug",
        lambda: {"llm_guardrail": SimpleNamespace(evaluator_type="llm")},
    )
    monkeypatch.setattr(tenant_config_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(tenant_config_service, "_get_available_guardrail_models", resolve_models)
    monkeypatch.setattr(tenant_config_service, "get_database", get_database)

    with pytest.raises(RuntimeError, match="model policy unavailable"):
        await tenant_config_service.set_guardrail_available_in_catalog(
            "llm_guardrail",
            available=True,
            updated_by="test-user",
        )

    get_database.assert_not_awaited()


@pytest.mark.asyncio
async def test_catalog_availability_validates_response_before_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = SimpleNamespace(
        get_db_guardrail=AsyncMock(return_value={"available_in_catalog": True}),
        set_db_guardrail_available_in_catalog=AsyncMock(),
    )
    monkeypatch.setattr(
        tenant_config_service,
        "_guardrail_definitions_by_slug",
        lambda: {"deterministic_guardrail": SimpleNamespace(evaluator_type="deterministic")},
    )
    monkeypatch.setattr(tenant_config_service, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(
        tenant_config_service,
        "_guardrail_setting_payload",
        Mock(side_effect=RuntimeError("invalid catalog response")),
    )

    with pytest.raises(RuntimeError, match="invalid catalog response"):
        await tenant_config_service.set_guardrail_available_in_catalog(
            "deterministic_guardrail",
            available=False,
            updated_by="test-user",
        )

    db.set_db_guardrail_available_in_catalog.assert_not_awaited()


@pytest.mark.asyncio
async def test_guardrail_setting_revalidates_model_before_persisting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = "openai/gpt-5.4-mini"
    resolve_models = AsyncMock(side_effect=[(model,), ()])
    monkeypatch.setattr(
        tenant_config_service,
        "_guardrail_definitions_by_slug",
        lambda: {"llm_guardrail": SimpleNamespace(evaluator_type="llm")},
    )
    monkeypatch.setattr(tenant_config_service, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(tenant_config_service, "_get_available_guardrail_models", resolve_models)
    monkeypatch.setattr(tenant_config_service, "validate_guardrail_config", lambda _definition, config: config)
    get_database = AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(tenant_config_service, "get_database", get_database)

    with pytest.raises(ValueError, match="model must be one of"):
        await tenant_config_service.set_guardrail_setting(
            "llm_guardrail",
            policy="policy",
            replacement_message="blocked",
            model=model,
            config={},
            cadence="every_turn",
            updated_by="test-user",
        )

    assert resolve_models.await_count == 2
    get_database.assert_awaited_once()
