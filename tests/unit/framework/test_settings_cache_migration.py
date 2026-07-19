"""Tests for the SharedCache migration in ``SettingsService``.

Covers:
- ``get_settings`` returns a cached dict on hit (skipping the DB call)
- ``get_settings`` writes through the cache on miss
- ``update_user_settings`` writes the merged result through the cache
- ``reset_user_settings`` writes DEFAULT_SETTINGS through the cache
- Cache keys are tenant-scoped so cross-tenant hits are impossible
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.services import settings_service as settings_service_module
from framework.services.settings_service import DEFAULT_SETTINGS, InvalidSettingsUpdateError, SettingsService

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.fixture(autouse=True)
def _isolate_settings_cache(monkeypatch):
    """Swap in a fresh SharedCache per test so state doesn't leak.

    Also forces ``REDIS_URL`` to ``None`` so the SharedCache falls back
    to the in-process LRU. Without this, CI (which runs a real Redis)
    would persist cache entries across tests via the shared Redis
    namespace, poisoning later tests with earlier tests' data.
    """
    from config import settings as config_settings
    from framework.utils.shared_cache import SharedCache

    monkeypatch.setattr(config_settings, "REDIS_URL", None, raising=False)

    fresh = SharedCache(cache_name="user_settings_test", ttl_sec=300)
    monkeypatch.setattr(settings_service_module, "_settings_cache", fresh)
    yield fresh


class _StubDB:
    """Minimal async DB that records calls and returns a fixed override."""

    def __init__(self, override: dict[str, Any] | None = None) -> None:
        self._override = override
        self.get_calls = 0
        self.upserts: list[tuple[str, dict[str, Any]]] = []

    async def get_user_settings(self, user_id: str) -> Any:
        self.get_calls += 1
        if self._override is None:
            return None
        return type("UserSettings", (), {"settings": self._override})()

    async def upsert_user_settings(self, user_id: str, settings: dict[str, Any]) -> Any:
        self.upserts.append((user_id, settings))
        self._override = SettingsService._deep_merge(self._override or {}, settings)
        return type("UserSettings", (), {"settings": self._override})()


async def _make_service(monkeypatch, override: dict[str, Any] | None = None) -> tuple[SettingsService, _StubDB]:
    svc = SettingsService()
    stub_db = _StubDB(override=override)
    monkeypatch.setattr(settings_service_module, "get_database", AsyncMock(return_value=stub_db))
    return svc, stub_db


@pytest.mark.asyncio
async def test_get_settings_writes_miss_through_to_cache(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")

    svc, stub_db = await _make_service(monkeypatch, override={"personalization": {"aboutUser": "Justin"}})

    first = await svc.get_settings("user-1")
    assert first["personalization"]["aboutUser"] == "Justin"
    assert stub_db.get_calls == 1

    # Second call should hit the cache and skip the DB entirely.
    second = await svc.get_settings("user-1")
    assert second["personalization"]["aboutUser"] == "Justin"
    assert stub_db.get_calls == 1


@pytest.mark.asyncio
async def test_current_cache_hit_does_not_repeat_legacy_normalization(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    svc, stub_db = await _make_service(monkeypatch, override={"general": {"reasoningEffort": "medium"}})

    first = await svc.get_settings("user-1")
    monkeypatch.setattr(
        SettingsService,
        "_normalize_settings",
        staticmethod(lambda _settings: pytest.fail("current cache entries must already be normalized")),
    )

    second = await svc.get_settings("user-1")

    assert second == first
    assert second is not first
    assert stub_db.get_calls == 1


@pytest.mark.asyncio
async def test_cache_keys_are_tenant_scoped(monkeypatch, _isolate_settings_cache):
    tenant_ctx = {"current": "tenant-a"}
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: tenant_ctx["current"])

    svc, stub_db = await _make_service(monkeypatch, override={"personalization": {"aboutUser": "A"}})

    await svc.get_settings("user-1")
    assert stub_db.get_calls == 1

    # Switching tenants must force a fresh DB fetch even with the same user id.
    tenant_ctx["current"] = "tenant-b"
    await svc.get_settings("user-1")
    assert stub_db.get_calls == 2


@pytest.mark.asyncio
async def test_update_user_settings_writes_through_cache(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    invalidations: list[dict[str, str]] = []
    monkeypatch.setattr(
        settings_service_module,
        "invalidate_user_prompt_block_cache",
        lambda **kwargs: invalidations.append(kwargs),
    )

    svc, stub_db = await _make_service(monkeypatch, override={"personalization": {"aboutUser": "old"}})

    # Prime the cache with the initial value.
    await svc.get_settings("user-1")
    assert stub_db.get_calls == 1

    # Now update — the new merged value should appear on the next cache read
    # without a second DB fetch.
    await svc.update_user_settings("user-1", {"personalization": {"aboutUser": "new"}})
    assert stub_db.upserts, "update_user_settings must hit the DB"

    fresh = await svc.get_settings("user-1")
    assert fresh["personalization"]["aboutUser"] == "new"
    # get_settings after update must have served from the cache (no extra get_calls)
    assert stub_db.get_calls == 1
    assert invalidations == [{"tenant_id": "tenant-a", "user_id": "user-1"}]


def test_default_settings_omit_removed_tool_selection():
    svc = SettingsService()

    defaults = svc.get_default_settings()

    assert "tools" not in defaults


@pytest.mark.asyncio
async def test_update_user_settings_rejects_removed_tool_selection(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(settings_service_module, "invalidate_user_prompt_block_cache", lambda **_: None)

    svc, stub_db = await _make_service(monkeypatch, override={})

    with pytest.raises(ValueError, match="settings.tools is no longer supported"):
        await svc.update_user_settings(
            "user-1",
            {
                "tools": {"selectedTools": ["calculator"], "hasExplicitToolSelection": True},
                "personalization": {"aboutUser": "Ada"},
            },
        )

    assert stub_db.upserts == []


@pytest.mark.asyncio
async def test_unsupported_model_settings_fall_back_to_defaults(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")

    svc, _stub_db = await _make_service(
        monkeypatch,
        override={
            "model": {
                "selectedModel": "gpt-4.1",
                "pinnedDefaultModel": "gpt-4.1",
                "backgroundModel": "gpt-4.1",
                "subAgentModel": "gpt-4.1",
            }
        },
    )

    current = await svc.get_settings("user-1")

    assert current["model"]["selectedModel"] == DEFAULT_SETTINGS["model"]["selectedModel"]
    assert current["model"]["pinnedDefaultModel"] is None
    assert current["model"]["backgroundModel"] == DEFAULT_SETTINGS["model"]["backgroundModel"]
    assert current["model"]["subAgentModel"] == DEFAULT_SETTINGS["model"]["subAgentModel"]


@pytest.mark.asyncio
async def test_update_user_settings_rejects_unsupported_models(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(settings_service_module, "invalidate_user_prompt_block_cache", lambda **_: None)

    svc, stub_db = await _make_service(monkeypatch, override={})

    with pytest.raises(ValueError, match="Unsupported settings.model.subAgentModel 'gpt-4.1'"):
        await svc.update_user_settings(
            "user-1",
            {
                "model": {
                    "selectedModel": "openai/gpt-5.4",
                    "subAgentModel": "gpt-4.1",
                }
            },
        )

    assert stub_db.upserts == []


@pytest.mark.asyncio
async def test_update_user_settings_rejects_whitespace_repaired_model_ids(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(settings_service_module, "invalidate_user_prompt_block_cache", lambda **_: None)

    svc, stub_db = await _make_service(monkeypatch, override={})

    with pytest.raises(ValueError, match="leading or trailing whitespace"):
        await svc.update_user_settings("user-1", {"model": {"selectedModel": " openai/gpt-5.4 "}})

    assert stub_db.upserts == []


@pytest.mark.asyncio
async def test_update_user_settings_rejects_non_object_model_settings(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(settings_service_module, "invalidate_user_prompt_block_cache", lambda **_: None)

    svc, stub_db = await _make_service(monkeypatch, override={})

    with pytest.raises(ValueError, match="settings.model must be an object"):
        await svc.update_user_settings("user-1", {"model": "null"})

    assert stub_db.upserts == []


@pytest.mark.asyncio
async def test_update_user_settings_rejects_null_required_model_settings(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(settings_service_module, "invalidate_user_prompt_block_cache", lambda **_: None)

    svc, stub_db = await _make_service(monkeypatch, override={})

    with pytest.raises(ValueError, match="settings.model.selectedModel is required"):
        await svc.update_user_settings("user-1", {"model": {"selectedModel": None}})

    assert stub_db.upserts == []


@pytest.mark.asyncio
async def test_update_user_settings_rejects_invalid_models_before_dev_fallback(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(settings_service_module.app_settings, "DEV_AUTH_BYPASS", True)
    get_database_mock = AsyncMock()
    monkeypatch.setattr(settings_service_module, "get_database", get_database_mock)

    svc = SettingsService()

    with pytest.raises(ValueError, match="Unsupported settings.model.subAgentModel 'gpt-4.1'"):
        await svc.update_user_settings("user-1", {"model": {"subAgentModel": "gpt-4.1"}})

    get_database_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_user_settings_dev_fallback_handles_database_errors(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(settings_service_module.app_settings, "DEV_AUTH_BYPASS", True)
    monkeypatch.setattr(settings_service_module, "get_database", AsyncMock(side_effect=RuntimeError("db down")))
    monkeypatch.setattr(settings_service_module, "invalidate_user_prompt_block_cache", lambda **_: None)

    svc = SettingsService()

    merged = await svc.update_user_settings(
        "user-1",
        {"model": {"subAgentModel": "openai/gpt-5.4-mini"}},
    )

    assert merged["model"]["subAgentModel"] == "openai/gpt-5.4-mini"


@pytest.mark.asyncio
async def test_reset_user_settings_writes_defaults_through_cache(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    invalidations: list[dict[str, str]] = []
    monkeypatch.setattr(
        settings_service_module,
        "invalidate_user_prompt_block_cache",
        lambda **kwargs: invalidations.append(kwargs),
    )

    svc, stub_db = await _make_service(monkeypatch, override={"personalization": {"aboutUser": "bob"}})

    # Prime with the custom value.
    custom = await svc.get_settings("user-1")
    assert custom["personalization"]["aboutUser"] == "bob"

    # Reset — cache should now return defaults.
    await svc.reset_user_settings("user-1")
    reset = await svc.get_settings("user-1")
    assert reset["personalization"]["aboutUser"] == DEFAULT_SETTINGS["personalization"]["aboutUser"]
    assert invalidations == [{"tenant_id": "tenant-a", "user_id": "user-1"}]


@pytest.mark.asyncio
async def test_get_settings_requires_tenant_context(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: None)
    monkeypatch.setattr(settings_service_module, "get_database", AsyncMock())

    svc = SettingsService()

    with pytest.raises(RuntimeError, match="requires an active tenant context"):
        await svc.get_settings("user-1")

    settings_service_module.get_database.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_user_settings_requires_tenant_context(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: None)
    monkeypatch.setattr(settings_service_module, "get_database", AsyncMock())

    svc = SettingsService()

    with pytest.raises(RuntimeError, match="requires an active tenant context"):
        await svc.update_user_settings("user-1", {"personalization": {"aboutUser": "new"}})

    settings_service_module.get_database.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_user_settings_requires_tenant_context(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: None)
    monkeypatch.setattr(settings_service_module, "get_database", AsyncMock())

    svc = SettingsService()

    with pytest.raises(RuntimeError, match="requires an active tenant context"):
        await svc.reset_user_settings("user-1")

    settings_service_module.get_database.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_settings_handles_db_error_without_caching_defaults(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")

    svc = SettingsService()
    broken_db = type(
        "BrokenDB",
        (),
        {
            "get_user_settings": AsyncMock(side_effect=RuntimeError("db down")),
        },
    )()
    monkeypatch.setattr(settings_service_module, "get_database", AsyncMock(return_value=broken_db))

    first = await svc.get_settings("user-1")
    # Defaults come back on error but should NOT be cached — next call still
    # hits the DB so recovery is immediate once the backend comes back.
    assert first["personalization"]["aboutUser"] == DEFAULT_SETTINGS["personalization"]["aboutUser"]

    broken_db.get_user_settings.assert_awaited()
    first_call_count = broken_db.get_user_settings.await_count

    # Second call: should try the DB again (broken DB means error-path was
    # not cached).
    await svc.get_settings("user-1")
    assert broken_db.get_user_settings.await_count == first_call_count + 1


@pytest.mark.asyncio
async def test_service_resolves_database_per_tenant_call(monkeypatch, _isolate_settings_cache):
    tenant_ctx = {"current": "tenant-a"}
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: tenant_ctx["current"])

    tenant_a_db = _StubDB(override={"personalization": {"aboutUser": "tenant-a"}})
    tenant_b_db = _StubDB(override={"personalization": {"aboutUser": "tenant-b"}})

    async def _get_database():
        return {"tenant-a": tenant_a_db, "tenant-b": tenant_b_db}[tenant_ctx["current"]]

    monkeypatch.setattr(settings_service_module, "get_database", _get_database)

    svc = SettingsService()

    tenant_a_settings = await svc.get_settings("user-1")
    tenant_ctx["current"] = "tenant-b"
    tenant_b_settings = await svc.get_settings("user-1")

    assert tenant_a_settings["personalization"]["aboutUser"] == "tenant-a"
    assert tenant_b_settings["personalization"]["aboutUser"] == "tenant-b"
    assert tenant_a_db.get_calls == 1
    assert tenant_b_db.get_calls == 1


@pytest.mark.parametrize(
    "invalid_settings",
    [
        {"auditProbe": {"enabled": True}},
        {"general": {"auditProbe": True}},
        {"capabilities": {"archiveEverything": True}},
        {"general": "medium"},
        {"generation": {"topPOverride": 1.1}},
        {"model": {"subAgentReasoningEffort": "extreme"}},
        {"autocomplete": {"triggerThreshold": 0}},
        {"personalization": {"voice": "friendly"}},
        {"tools": {"selectedTools": []}},
    ],
)
@pytest.mark.asyncio
async def test_update_user_settings_rejects_invalid_contract_before_database_access(
    monkeypatch,
    _isolate_settings_cache,
    invalid_settings,
):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    get_database = AsyncMock()
    monkeypatch.setattr(settings_service_module, "get_database", get_database)

    with pytest.raises(InvalidSettingsUpdateError):
        await SettingsService().update_user_settings("user-1", invalid_settings)

    get_database.assert_not_awaited()


@pytest.mark.parametrize(
    ("settings_patch", "expected_patch"),
    [
        ({"general": {"reasoningEffort": "medium"}}, {"general": {"reasoningEffort": "medium"}}),
        (
            {"personalization": {"aboutUser": "  Platform lead  "}},
            {"personalization": {"aboutUser": "Platform lead"}},
        ),
        (
            {"appearance": {"chatBackgroundCss": "linear-gradient(#fff, #eee)"}},
            {"appearance": {"chatBackgroundCss": "linear-gradient(#fff, #eee)"}},
        ),
        ({"capabilities": {"enableReflection": True}}, {"capabilities": {"enableReflection": True}}),
        (
            {"generation": {"maxTokensOverride": 2048, "topPOverride": 0.8}},
            {"generation": {"maxTokensOverride": 2048, "topPOverride": 0.8}},
        ),
        (
            {"model": {"selectedModel": "openai/gpt-5.4", "subAgentReasoningEffort": "high"}},
            {"model": {"selectedModel": "openai/gpt-5.4", "subAgentReasoningEffort": "high"}},
        ),
        (
            {"autocomplete": {"enabled": True, "triggerThreshold": 5, "debounceDelay": 250}},
            {"autocomplete": {"enabled": True, "triggerThreshold": 5, "debounceDelay": 250}},
        ),
    ],
    ids=["general", "personalization", "appearance", "capabilities", "generation", "model", "autocomplete"],
)
@pytest.mark.asyncio
async def test_update_user_settings_accepts_valid_partial_patch_for_every_section(
    monkeypatch,
    _isolate_settings_cache,
    settings_patch,
    expected_patch,
):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(settings_service_module, "invalidate_user_prompt_block_cache", lambda **_: None)
    svc, stub_db = await _make_service(monkeypatch, override={})

    await svc.update_user_settings("user-1", settings_patch)

    assert stub_db.upserts == [("user-1", expected_patch)]


@pytest.mark.asyncio
async def test_get_settings_normalizes_legacy_stored_data_field_by_field(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    svc, _stub_db = await _make_service(
        monkeypatch,
        override={
            "auditProbe": {"enabled": True},
            "general": {
                "auditProbe": True,
                "reasoningEffort": "extreme",
                "reasoningSummary": "concise",
            },
            "personalization": {"aboutUser": "  Platform lead  ", "voice": "friendly"},
            "appearance": {"chatBackgroundCss": False, "backgroundImage": "secret"},
            "capabilities": "medium",
            "generation": {"maxTokensOverride": 2048, "topPOverride": 1.5},
            "model": {
                "selectedModel": "gpt-4.1",
                "backgroundModel": "openai/gpt-5.4-mini",
                "selected_model": "openai/gpt-5.4",
            },
            "autocomplete": {"enabled": "true", "triggerThreshold": 0, "debounceDelay": 250},
        },
    )

    current = await svc.get_settings("user-1")

    assert set(current) == set(DEFAULT_SETTINGS)
    assert current["general"]["reasoningEffort"] == DEFAULT_SETTINGS["general"]["reasoningEffort"]
    assert current["general"]["reasoningSummary"] == "concise"
    assert "auditProbe" not in current["general"]
    assert current["personalization"] == {"aboutUser": "Platform lead"}
    assert current["appearance"] == DEFAULT_SETTINGS["appearance"]
    assert current["capabilities"] == DEFAULT_SETTINGS["capabilities"]
    assert current["generation"]["maxTokensOverride"] == 2048
    assert current["generation"]["topPOverride"] is None
    assert current["model"]["selectedModel"] == DEFAULT_SETTINGS["model"]["selectedModel"]
    assert current["model"]["backgroundModel"] == "openai/gpt-5.4-mini"
    assert "selected_model" not in current["model"]
    assert current["autocomplete"]["enabled"] is False
    assert current["autocomplete"]["triggerThreshold"] == 30
    assert current["autocomplete"]["debounceDelay"] == 250


@pytest.mark.asyncio
async def test_get_settings_normalizes_legacy_cached_data_without_database_access(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    get_database = AsyncMock()
    monkeypatch.setattr(settings_service_module, "get_database", get_database)
    await _isolate_settings_cache.set(
        "tenant-a:user-1",
        {
            "general": {"reasoningEffort": "medium", "auditProbe": True},
            "capabilities": {"archiveEverything": True},
        },
    )

    current = await SettingsService().get_settings("user-1")

    assert current["general"]["reasoningEffort"] == "medium"
    assert "auditProbe" not in current["general"]
    assert current["capabilities"] == DEFAULT_SETTINGS["capabilities"]
    get_database.assert_not_awaited()

    upgraded = await _isolate_settings_cache.get("tenant-a:user-1")
    assert upgraded == {"schemaVersion": 1, "settings": current}


@pytest.mark.asyncio
async def test_get_settings_reloads_database_for_unknown_cache_schema(monkeypatch, _isolate_settings_cache):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    await _isolate_settings_cache.set(
        "tenant-a:user-1",
        {"schemaVersion": 2, "settings": {"general": {"reasoningEffort": "high"}}},
    )
    svc, stub_db = await _make_service(monkeypatch, override={"general": {"reasoningEffort": "medium"}})

    current = await svc.get_settings("user-1")

    assert current["general"]["reasoningEffort"] == "medium"
    assert stub_db.get_calls == 1
    upgraded = await _isolate_settings_cache.get("tenant-a:user-1")
    assert upgraded == {"schemaVersion": 1, "settings": current}


@pytest.mark.asyncio
async def test_update_keeps_legacy_storage_untouched_but_omits_dead_keys_from_response(
    monkeypatch,
    _isolate_settings_cache,
):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(settings_service_module, "invalidate_user_prompt_block_cache", lambda **_: None)
    svc, stub_db = await _make_service(
        monkeypatch,
        override={"auditProbe": {"enabled": True}, "general": {"oldFlag": True}},
    )

    current = await svc.update_user_settings("user-1", {"general": {"reasoningEffort": "medium"}})

    assert current["general"]["reasoningEffort"] == "medium"
    assert "oldFlag" not in current["general"]
    assert "auditProbe" not in current
    assert stub_db._override["auditProbe"] == {"enabled": True}
    assert stub_db._override["general"]["oldFlag"] is True
