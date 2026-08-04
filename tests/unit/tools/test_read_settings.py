"""Unit tests for the ``read_settings`` tool."""

from copy import deepcopy
from unittest.mock import AsyncMock

from pydantic import ValidationError
import pytest

from agents.tool_defaults import SYSTEM_AGENT_TOOL_DEFAULTS
from config.settings import MAIN_AGENT_NAME
from framework.exceptions import ToolError
from framework.services.settings_service import DEFAULT_SETTINGS, SETTINGS_SECTION_MODELS
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id
from tools.settings import read_settings as read_settings_module

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _runtime(*, user_id: str | None = None):
    return build_tool_runtime_context(
        call_id="call_read_settings",
        tenant_id="tenant-a",
        user_id=user_id,
    )


def _settings_service(current_settings: dict) -> tuple[object, AsyncMock]:
    get_settings = AsyncMock(return_value=current_settings)
    service = type("SettingsService", (), {"get_settings": get_settings})()
    return service, get_settings


async def test_without_selectors_returns_compact_section_index_without_loading_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_settings_service = AsyncMock()
    monkeypatch.setattr(read_settings_module, "get_settings_service", get_settings_service)

    result = await read_settings_module.read_settings(
        runtime=_runtime(user_id=canonical_test_user_id("auth0|settings-reader"))
    )

    assert result.model_dump(mode="python") == {
        "mode": "index",
        "sections": [
            {"name": name, "setting_count": len(section_model.model_fields)}
            for name, section_model in SETTINGS_SECTION_MODELS.items()
        ],
    }
    get_settings_service.assert_not_awaited()


async def test_reads_only_selected_sections_in_canonical_path_order(monkeypatch: pytest.MonkeyPatch) -> None:
    user_id = canonical_test_user_id("auth0|settings-reader")
    current_settings = deepcopy(DEFAULT_SETTINGS)
    current_settings["general"]["showReasoning"] = False
    service, get_settings = _settings_service(current_settings)
    monkeypatch.setattr(read_settings_module, "get_settings_service", AsyncMock(return_value=service))

    result = await read_settings_module.read_settings(
        sections=["personalization", "general"],
        runtime=_runtime(user_id=user_id),
    )

    assert result.model_dump(mode="python") == {
        "mode": "values",
        "values": [
            {"path": "personalization.aboutUser", "value": ""},
            {"path": "general.streamingEnabled", "value": True},
            {"path": "general.verboseEnabled", "value": True},
            {"path": "general.followUpEnabled", "value": True},
            {"path": "general.titleRegenerationInterval", "value": 10},
            {"path": "general.showReasoning", "value": False},
        ],
    }
    get_settings.assert_awaited_once_with(user_id)


async def test_reads_only_exact_paths_in_requested_order(monkeypatch: pytest.MonkeyPatch) -> None:
    user_id = canonical_test_user_id("auth0|settings-reader")
    current_settings = deepcopy(DEFAULT_SETTINGS)
    current_settings["appearance"]["chatBackgroundCss"] = "linear-gradient(red, blue)"
    service, get_settings = _settings_service(current_settings)
    monkeypatch.setattr(read_settings_module, "get_settings_service", AsyncMock(return_value=service))

    result = await read_settings_module.read_settings(
        paths=["appearance.chatBackgroundCss", "capabilities.memoryEnabled"],
        runtime=_runtime(user_id=user_id),
    )

    assert result.model_dump(mode="python") == {
        "mode": "values",
        "values": [
            {"path": "appearance.chatBackgroundCss", "value": "linear-gradient(red, blue)"},
            {"path": "capabilities.memoryEnabled", "value": True},
        ],
    }
    get_settings.assert_awaited_once_with(user_id)


@pytest.mark.parametrize(
    ("sections", "paths", "error"),
    [
        (["general"], ["general.showReasoning"], "either sections or paths"),
        ([], None, "sections must contain between 1 and 3 items"),
        (["general", "general"], None, "sections must not contain duplicates"),
        (None, [], "paths must contain between 1 and 8 items"),
        (None, ["general.showReasoning", "general.showReasoning"], "paths must not contain duplicates"),
        (None, ["general.unknown"], "Unknown settings path: general.unknown"),
    ],
)
async def test_rejects_ambiguous_or_unknown_selectors(
    sections,
    paths,
    error: str,
) -> None:
    with pytest.raises(ToolError, match=error):
        await read_settings_module.read_settings(
            sections=sections,
            paths=paths,
            runtime=_runtime(user_id=canonical_test_user_id("auth0|settings-reader")),
        )


async def test_requires_runtime_user_context() -> None:
    with pytest.raises(ToolError, match="read_settings requires user_id context"):
        await read_settings_module.read_settings(runtime=_runtime())


async def test_wraps_settings_read_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    settings_service = type(
        "SettingsService",
        (),
        {"get_settings": AsyncMock(side_effect=RuntimeError("database unavailable"))},
    )()
    monkeypatch.setattr(
        read_settings_module,
        "get_settings_service",
        AsyncMock(return_value=settings_service),
    )

    with pytest.raises(ToolError, match="Unable to read current settings"):
        await read_settings_module.read_settings(
            sections=["general"],
            runtime=_runtime(user_id=canonical_test_user_id("auth0|settings-reader")),
        )


async def test_tool_contract_is_read_only_user_scoped_and_context_bounded() -> None:
    registered = read_settings_module.read_settings.get()

    assert registered.name == "read_settings"
    assert registered.auth == "user"
    assert registered.approval_config is None
    assert registered.supports_async is False
    assert registered.evictable is True
    assert registered.cache == "never"
    assert registered.args_schema is not None

    schema = registered.args_schema.model_json_schema()
    assert schema["properties"]["sections"]["anyOf"][0]["maxItems"] == 3
    assert schema["properties"]["paths"]["anyOf"][0]["maxItems"] == 8
    with pytest.raises(ValidationError):
        registered.args_schema.model_validate({"sections": []})
    with pytest.raises(ValidationError):
        registered.args_schema.model_validate({"paths": ["general.showReasoning"] * 9})


async def test_tool_section_registry_matches_canonical_settings_contract() -> None:
    assert tuple(SETTINGS_SECTION_MODELS) == read_settings_module._SETTINGS_SECTIONS
    assert {
        f"{section}.{field.alias or field_name}"
        for section, section_model in SETTINGS_SECTION_MODELS.items()
        for field_name, field in section_model.model_fields.items()
    } == read_settings_module._SETTING_PATHS


async def test_tool_is_seeded_only_to_main_agent() -> None:
    consumers = {
        agent_name for agent_name, tool_names in SYSTEM_AGENT_TOOL_DEFAULTS.items() if "read_settings" in tool_names
    }

    assert consumers == {MAIN_AGENT_NAME}
