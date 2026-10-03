"""Contract, persistence, and tenant-isolation tests for ``SettingsService``."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

from pydantic import ValidationError
import pytest

from framework.services import settings_service as settings_service_module
from framework.services.settings_service import DEFAULT_SETTINGS, SettingsPatch, SettingsService

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _StubDB:
    def __init__(self, override: Any = None) -> None:
        self._override = override
        self.get_calls = 0
        self.upserts: list[tuple[str, dict[str, Any]]] = []
        self.replacements: list[tuple[str, dict[str, Any]]] = []

    async def get_user_settings(self, user_id: str) -> Any:
        self.get_calls += 1
        if self._override is None:
            return None
        return type("UserSettings", (), {"settings": self._override})()

    async def upsert_user_settings(
        self,
        user_id: str,
        settings: dict[str, Any],
        *,
        validate_merged,
    ) -> Any:
        existing = validate_merged({} if self._override is None else self._override)
        merged = validate_merged(SettingsService._deep_merge(existing, settings))
        self.upserts.append((user_id, settings))
        self._override = merged
        return type("UserSettings", (), {"settings": self._override})()

    async def replace_user_settings(self, user_id: str, settings: dict[str, Any]) -> Any:
        self.replacements.append((user_id, settings))
        self._override = SettingsService._deep_merge(settings, {})
        return type("UserSettings", (), {"settings": self._override})()


async def _make_service(monkeypatch, override: Any = None) -> tuple[SettingsService, _StubDB]:
    service = SettingsService()
    database = _StubDB(override=override)
    monkeypatch.setattr(settings_service_module, "get_database", AsyncMock(return_value=database))
    return service, database


def _patch(settings: dict[str, Any]) -> SettingsPatch:
    return SettingsPatch.model_validate(settings)


def test_personalization_patch_accepts_structured_profile_fields():
    patch = _patch(
        {
            "personalization": {
                "aboutUser": "CSM leader",
                "nickname": "Jay",
                "role": "Head of Sales",
                "location": "Austin",
            }
        }
    )
    dumped = patch.to_update_dict()["personalization"]
    assert dumped == {
        "aboutUser": "CSM leader",
        "nickname": "Jay",
        "role": "Head of Sales",
        "location": "Austin",
    }


def test_defaults_include_portable_client_and_memory_preferences():
    assert DEFAULT_SETTINGS["general"]["showReasoning"] is True
    assert DEFAULT_SETTINGS["capabilities"]["memoryEnabled"] is True
    assert "archivalAutoRecall" not in DEFAULT_SETTINGS["capabilities"]
    assert "generation" not in DEFAULT_SETTINGS
    assert set(DEFAULT_SETTINGS["model"]) == {"selectedChatAgentId"}
    assert DEFAULT_SETTINGS["model"]["selectedChatAgentId"] is None


@pytest.mark.asyncio
async def test_get_settings_returns_fresh_portable_preferences(monkeypatch):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    selected_chat_agent_id = str(uuid4())
    service, database = await _make_service(
        monkeypatch,
        override={
            "personalization": {"aboutUser": "Justin"},
            "general": {"showReasoning": False},
            "model": {"selectedChatAgentId": selected_chat_agent_id},
        },
    )

    first = await service.get_settings("user-1")
    assert first["personalization"]["aboutUser"] == "Justin"
    assert first["general"]["showReasoning"] is False
    assert first["model"]["selectedChatAgentId"] == selected_chat_agent_id

    first["general"]["showReasoning"] = True
    second = await service.get_settings("user-1")

    assert second["general"]["showReasoning"] is False
    assert second is not first
    assert database.get_calls == 2


@pytest.mark.parametrize(
    "override",
    [
        {"general": {"showReasoning": "false"}},
        {"model": {"selectedChatAgentId": "a" * 256}},
    ],
)
@pytest.mark.asyncio
async def test_get_settings_rejects_invalid_persisted_contract(monkeypatch, override):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    service, _database = await _make_service(monkeypatch, override=override)

    with pytest.raises(ValidationError):
        await service.get_settings("user-1")


@pytest.mark.asyncio
async def test_update_user_settings_writes_typed_patch(monkeypatch):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    invalidations: list[dict[str, str]] = []
    monkeypatch.setattr(
        settings_service_module,
        "invalidate_user_prompt_block_cache",
        lambda **kwargs: invalidations.append(kwargs),
    )
    service, database = await _make_service(
        monkeypatch,
        override={
            "personalization": {
                "aboutUser": "old",
                "nickname": "Old Nickname",
                "role": "Old Role",
                "location": "Old Location",
            }
        },
    )

    selected_chat_agent_id = str(uuid4())
    patch = _patch(
        {
            "personalization": {
                "aboutUser": "new",
                "nickname": "Ace",
                "role": "Head of Sales",
                "location": "Austin",
            },
            "general": {"showReasoning": False},
            "model": {"selectedChatAgentId": selected_chat_agent_id},
        }
    )

    await service.get_settings("user-1")
    await service.update_user_settings("user-1", patch)
    current = await service.get_settings("user-1")

    assert database.upserts == [("user-1", patch.to_update_dict())]
    assert database.get_calls == 2
    assert current["personalization"]["aboutUser"] == "new"
    assert current["personalization"]["nickname"] == "Ace"
    assert current["personalization"]["role"] == "Head of Sales"
    assert current["personalization"]["location"] == "Austin"
    assert current["model"]["selectedChatAgentId"] == selected_chat_agent_id
    assert invalidations == [{"tenant_id": "tenant-a", "user_id": "user-1"}]


@pytest.mark.parametrize(
    "invalid_override",
    [
        {"general": {"showReasoning": "false"}},
        ["not", "a", "settings", "object"],
    ],
)
@pytest.mark.asyncio
async def test_update_user_settings_rejects_invalid_persisted_result(monkeypatch, invalid_override):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    invalidate = AsyncMock()
    monkeypatch.setattr(settings_service_module, "invalidate_user_prompt_block_cache", invalidate)
    service, database = await _make_service(monkeypatch, override=invalid_override)
    patch = _patch({"appearance": {"chatBackgroundCss": ""}})

    with pytest.raises(ValidationError):
        await service.update_user_settings("user-1", patch)

    assert database.upserts == []
    assert database._override == invalid_override
    invalidate.assert_not_called()


@pytest.mark.asyncio
async def test_update_user_settings_dev_fallback_handles_database_errors(monkeypatch):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(settings_service_module.app_settings, "DEV_AUTH_BYPASS", True)
    monkeypatch.setattr(settings_service_module, "get_database", AsyncMock(side_effect=RuntimeError("db down")))
    monkeypatch.setattr(settings_service_module, "invalidate_user_prompt_block_cache", lambda **_: None)

    current = await SettingsService().update_user_settings(
        "user-1",
        _patch({"appearance": {"chatBackgroundCss": "#0b1f3a"}}),
    )

    assert current["appearance"]["chatBackgroundCss"] == "#0b1f3a"


@pytest.mark.asyncio
async def test_reset_user_settings_replaces_persisted_overrides(monkeypatch):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    invalidations: list[dict[str, str]] = []
    monkeypatch.setattr(
        settings_service_module,
        "invalidate_user_prompt_block_cache",
        lambda **kwargs: invalidations.append(kwargs),
    )
    service, database = await _make_service(monkeypatch, override={"personalization": {"aboutUser": "Bob"}})

    await service.get_settings("user-1")
    await service.reset_user_settings("user-1")
    current = await service.get_settings("user-1")

    assert current == DEFAULT_SETTINGS
    assert database.replacements == [("user-1", {})]
    assert database.get_calls == 2
    assert invalidations == [{"tenant_id": "tenant-a", "user_id": "user-1"}]


@pytest.mark.parametrize("operation", ["get", "update", "reset"])
@pytest.mark.asyncio
async def test_settings_operations_require_tenant_context(monkeypatch, operation):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: None)
    get_database = AsyncMock()
    monkeypatch.setattr(settings_service_module, "get_database", get_database)
    service = SettingsService()

    with pytest.raises(RuntimeError, match="requires an active tenant context"):
        if operation == "get":
            await service.get_settings("user-1")
        elif operation == "update":
            await service.update_user_settings("user-1", _patch({"personalization": {"aboutUser": "new"}}))
        else:
            await service.reset_user_settings("user-1")

    get_database.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_settings_surfaces_database_errors(monkeypatch):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(settings_service_module.app_settings, "DEV_AUTH_BYPASS", False)
    broken_database = type(
        "BrokenDB",
        (),
        {"get_user_settings": AsyncMock(side_effect=RuntimeError("db down"))},
    )()
    monkeypatch.setattr(settings_service_module, "get_database", AsyncMock(return_value=broken_database))

    with pytest.raises(RuntimeError, match="db down"):
        await SettingsService().get_settings("user-1")


@pytest.mark.asyncio
async def test_get_settings_dev_fallback_retries_database(monkeypatch):
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr(settings_service_module.app_settings, "DEV_AUTH_BYPASS", True)
    broken_database = type(
        "BrokenDB",
        (),
        {"get_user_settings": AsyncMock(side_effect=RuntimeError("db down"))},
    )()
    monkeypatch.setattr(settings_service_module, "get_database", AsyncMock(return_value=broken_database))

    first = await SettingsService().get_settings("user-1")
    await SettingsService().get_settings("user-1")

    assert first == DEFAULT_SETTINGS
    assert broken_database.get_user_settings.await_count == 2


@pytest.mark.asyncio
async def test_service_resolves_database_per_tenant_call(monkeypatch):
    tenant = {"current": "tenant-a"}
    monkeypatch.setattr(settings_service_module, "get_current_tenant", lambda: tenant["current"])
    tenant_a_database = _StubDB(override={"personalization": {"aboutUser": "tenant-a"}})
    tenant_b_database = _StubDB(override={"personalization": {"aboutUser": "tenant-b"}})

    async def _get_database():
        return {"tenant-a": tenant_a_database, "tenant-b": tenant_b_database}[tenant["current"]]

    monkeypatch.setattr(settings_service_module, "get_database", _get_database)
    service = SettingsService()

    tenant_a_settings = await service.get_settings("user-1")
    tenant["current"] = "tenant-b"
    tenant_b_settings = await service.get_settings("user-1")

    assert tenant_a_settings["personalization"]["aboutUser"] == "tenant-a"
    assert tenant_b_settings["personalization"]["aboutUser"] == "tenant-b"
    assert tenant_a_database.get_calls == 1
    assert tenant_b_database.get_calls == 1
