"""Unit tests for the ``read_settings`` tool."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from pydantic import ValidationError
import pytest

from agentflow_core.bundled.agents.tool_defaults import SYSTEM_AGENT_TOOL_DEFAULTS
from agentflow_core.bundled.tools.settings import read_settings as read_settings_module
from agentflow_core.catalog.agent_tool_assignment_service import ActiveAgentToolAssignments
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.context.tool_context import clear_context, set_auth_principal, set_knowledge_bases
from agentflow_core.exceptions import ToolError, ToolValidationError
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.models.settings_patch import SETTINGS_SECTION_MODELS
from agentflow_core.settings.reader import DEFAULT_SETTINGS
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.asyncio]

_AGENT_ID = "agent-123"


@pytest.fixture(autouse=True)
def _assignment_store(monkeypatch):
    monkeypatch.setattr(read_settings_module, "AgentDefinitionStore", lambda db: db)
    monkeypatch.setattr(read_settings_module, "AgentAssignmentStore", lambda db: db)


def _runtime(*, user_id: str | None = None, agent_id: str | None = None):
    return build_tool_runtime_context(
        call_id="call_read_settings",
        tenant_id="tenant-a",
        user_id=user_id,
        agent_id=agent_id,
    )


def _settings_service(current_settings: dict) -> tuple[object, AsyncMock]:
    get_settings = AsyncMock(return_value=current_settings)
    service = SimpleNamespace(get_settings=get_settings)
    return service, get_settings


def _agent(*, is_active: bool = True) -> AgentConfig:
    return AgentConfig(
        id=_AGENT_ID,
        name="ConfiguredAgent",
        description="Handles configured work",
        icon="bolt",
        icon_color="blue",
        is_active=is_active,
        voice="efficient",
        style="step-by-step",
        verbosity="low",
        max_turns=12,
        additional_context={"region": "emea"},
    )


def _database(agent: AgentConfig | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        get_agent=AsyncMock(return_value=agent),
        get_knowledge_bases=AsyncMock(return_value=["kb-1"]),
        get_skills=AsyncMock(return_value=["skill-1"]),
        get_artifacts=AsyncMock(return_value=["artifact-1"]),
    )


def _authenticated_runtime(*, agent_id: str | None = None):
    return _runtime(
        user_id=canonical_test_user_id("auth0|settings-reader"),
        agent_id=agent_id,
    )


async def test_without_scope_returns_compact_scope_index_without_loading_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_settings_service = AsyncMock()
    get_database = AsyncMock()
    monkeypatch.setattr(read_settings_module, "get_settings_service", get_settings_service)
    monkeypatch.setattr(read_settings_module, "get_database", get_database)

    result = await read_settings_module.read_settings(runtime=_authenticated_runtime())

    assert result.model_dump(mode="python") == {
        "mode": "scopes",
        "scopes": [
            {"name": "user", "section_count": 6, "target": "current_user"},
            {"name": "agent", "section_count": 6, "target": "active_agent"},
        ],
    }
    get_settings_service.assert_not_awaited()
    get_database.assert_not_awaited()


async def test_user_scope_returns_section_index_without_loading_values(monkeypatch: pytest.MonkeyPatch) -> None:
    get_settings_service = AsyncMock()
    monkeypatch.setattr(read_settings_module, "get_settings_service", get_settings_service)

    result = await read_settings_module.read_settings(scope="user", runtime=_authenticated_runtime())

    assert result.model_dump(mode="python") == {
        "mode": "index",
        "scope": "user",
        "sections": [
            {"name": name, "setting_count": len(section_model.model_fields), "admin_only_setting_count": 0}
            for name, section_model in SETTINGS_SECTION_MODELS.items()
        ],
    }
    get_settings_service.assert_not_awaited()


async def test_agent_scope_index_hides_admin_paths_for_non_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(read_settings_module, "get_is_tenant_admin", lambda: False)

    result = await read_settings_module.read_settings(scope="agent", runtime=_authenticated_runtime())

    sections = {section.name: section for section in result.sections}
    assert sections["prompts"].setting_count == 2
    assert sections["prompts"].admin_only_setting_count == 3
    assert sections["resources"].setting_count == 4


async def test_agent_scope_index_exposes_prompt_configuration_to_tenant_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(read_settings_module, "get_is_tenant_admin", lambda: True)

    result = await read_settings_module.read_settings(scope="agent", runtime=_authenticated_runtime())

    sections = {section.name: section for section in result.sections}
    assert sections["prompts"].setting_count == 5
    assert sections["prompts"].admin_only_setting_count == 0


async def test_reads_user_sections_in_canonical_path_order(monkeypatch: pytest.MonkeyPatch) -> None:
    user_id = canonical_test_user_id("auth0|settings-reader")
    current_settings = deepcopy(DEFAULT_SETTINGS)
    current_settings["general"]["showReasoning"] = False
    service, get_settings = _settings_service(current_settings)
    monkeypatch.setattr(read_settings_module, "get_settings_service", AsyncMock(return_value=service))

    result = await read_settings_module.read_settings(
        scope="user",
        sections=["personalization", "general"],
        runtime=_runtime(user_id=user_id),
    )

    assert result.model_dump(mode="python") == {
        "mode": "values",
        "scope": "user",
        "values": [
            {"path": "personalization.aboutUser", "value": ""},
            {"path": "personalization.nickname", "value": ""},
            {"path": "personalization.role", "value": ""},
            {"path": "personalization.location", "value": ""},
            {"path": "general.streamingEnabled", "value": True},
            {"path": "general.verboseEnabled", "value": True},
            {"path": "general.followUpEnabled", "value": True},
            {"path": "general.titleRegenerationInterval", "value": 10},
            {"path": "general.showReasoning", "value": False},
        ],
    }
    get_settings.assert_awaited_once_with(user_id)


async def test_reads_only_exact_user_paths_in_requested_order(monkeypatch: pytest.MonkeyPatch) -> None:
    user_id = canonical_test_user_id("auth0|settings-reader")
    current_settings = deepcopy(DEFAULT_SETTINGS)
    current_settings["appearance"]["chatBackgroundCss"] = "linear-gradient(red, blue)"
    service, get_settings = _settings_service(current_settings)
    monkeypatch.setattr(read_settings_module, "get_settings_service", AsyncMock(return_value=service))

    result = await read_settings_module.read_settings(
        scope="user",
        paths=["appearance.chatBackgroundCss", "capabilities.memoryEnabled"],
        runtime=_runtime(user_id=user_id),
    )

    assert result.model_dump(mode="python") == {
        "mode": "values",
        "scope": "user",
        "values": [
            {"path": "appearance.chatBackgroundCss", "value": "linear-gradient(red, blue)"},
            {"path": "capabilities.memoryEnabled", "value": True},
        ],
    }
    get_settings.assert_awaited_once_with(user_id)


async def test_reads_active_agent_core_config_without_loading_unselected_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = _database(_agent())
    get_prompt_config_service = AsyncMock()
    get_tool_assignments = AsyncMock()
    monkeypatch.setattr(read_settings_module, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(read_settings_module, "get_prompt_config_service", get_prompt_config_service)
    monkeypatch.setattr(read_settings_module, "get_active_agent_tool_assignments", get_tool_assignments)

    result = await read_settings_module.read_settings(
        scope="agent",
        paths=["response.voice", "model.maxTurns", "context.additionalContext"],
        runtime=_authenticated_runtime(agent_id=_AGENT_ID),
    )

    assert result.model_dump(mode="python") == {
        "mode": "values",
        "scope": "agent",
        "agent_id": _AGENT_ID,
        "agent_name": "ConfiguredAgent",
        "values": [
            {"path": "response.voice", "value": "efficient"},
            {"path": "model.maxTurns", "value": 12},
            {"path": "context.additionalContext", "value": {"region": "emea"}},
        ],
    }
    database.get_agent.assert_awaited_once_with(_AGENT_ID)
    database.get_knowledge_bases.assert_not_awaited()
    database.get_skills.assert_not_awaited()
    database.get_artifacts.assert_not_awaited()
    get_tool_assignments.assert_not_awaited()
    get_prompt_config_service.assert_not_awaited()


async def test_explicit_agent_id_overrides_executing_agent_id(monkeypatch: pytest.MonkeyPatch) -> None:
    database = _database(_agent())
    monkeypatch.setattr(read_settings_module, "get_database", AsyncMock(return_value=database))

    await read_settings_module.read_settings(
        scope="agent",
        agent_id=_AGENT_ID,
        paths=["response.style"],
        runtime=_authenticated_runtime(agent_id="executing-agent"),
    )

    database.get_agent.assert_awaited_once_with(_AGENT_ID)


async def test_resource_section_loads_each_assignment_source_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        read_settings_module, "runtime_visible_knowledge_base_scope", AsyncMock(side_effect=lambda ids: ids)
    )
    database = _database(_agent())
    get_tool_assignments = AsyncMock(
        return_value={
            _AGENT_ID: ActiveAgentToolAssignments(
                agent_id=_AGENT_ID,
                agent_name="ConfiguredAgent",
                tool_ids=("tool-1",),
                tool_fingerprints=(("read_settings", "fingerprint"),),
            )
        }
    )
    monkeypatch.setattr(read_settings_module, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(read_settings_module, "get_active_agent_tool_assignments", get_tool_assignments)

    result = await read_settings_module.read_settings(
        scope="agent",
        sections=["resources"],
        runtime=_authenticated_runtime(agent_id=_AGENT_ID),
    )

    assert result.model_dump(mode="python")["values"] == [
        {"path": "resources.toolIds", "value": ["tool-1"]},
        {"path": "resources.knowledgeBaseIds", "value": ["kb-1"]},
        {"path": "resources.skillIds", "value": ["skill-1"]},
        {"path": "resources.artifactIds", "value": ["artifact-1"]},
    ]
    get_tool_assignments.assert_awaited_once_with(database, [_AGENT_ID])
    database.get_knowledge_bases.assert_awaited_once_with(_AGENT_ID)
    database.get_skills.assert_awaited_once_with(_AGENT_ID)
    database.get_artifacts.assert_awaited_once_with(_AGENT_ID)


@pytest.mark.parametrize("request_projection", [None, ["kb-1"]])
async def test_resource_settings_hide_durable_kb_assignments_outside_signed_scope(
    monkeypatch: pytest.MonkeyPatch,
    request_projection: list[str] | None,
) -> None:
    monkeypatch.setattr(
        read_settings_module, "runtime_visible_knowledge_base_scope", AsyncMock(side_effect=lambda ids: ids)
    )
    database = _database(_agent())
    monkeypatch.setattr(read_settings_module, "get_database", AsyncMock(return_value=database))
    set_auth_principal(
        authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|settings-reader"),
            tenant_name="tenant-a",
            runtime_provider="external",
            runtime_scope_path=({"provider": "external", "scopeType": "account", "scopeId": "account-1"},),
            runtime_effective_config={},
            runtime_context={
                "effectiveConfigDetail": {
                    "effectiveResourceBindings": [],
                    "governedResourceTypes": ["knowledge_base"],
                    "resourceDecisions": [],
                }
            },
        )
    )
    if request_projection is not None:
        set_knowledge_bases(request_projection)
    try:
        result = await read_settings_module.read_settings(
            scope="agent",
            paths=["resources.knowledgeBaseIds"],
            runtime=_authenticated_runtime(agent_id=_AGENT_ID),
        )
    finally:
        clear_context()

    assert result.values[0].value == []


async def test_resource_settings_use_request_projected_kb_assignments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        read_settings_module, "runtime_visible_knowledge_base_scope", AsyncMock(side_effect=lambda ids: ids)
    )
    database = _database(_agent())
    database.get_knowledge_bases.return_value = ["kb-local", "kb-foreign"]
    monkeypatch.setattr(read_settings_module, "get_database", AsyncMock(return_value=database))
    set_knowledge_bases(["kb-local"])
    try:
        result = await read_settings_module.read_settings(
            scope="agent",
            paths=["resources.knowledgeBaseIds"],
            runtime=_authenticated_runtime(agent_id=_AGENT_ID),
        )
    finally:
        clear_context()

    assert result.values[0].value == ["kb-local"]


async def test_exact_resource_path_does_not_load_other_assignment_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    database = _database(_agent())
    monkeypatch.setattr(read_settings_module, "get_database", AsyncMock(return_value=database))

    result = await read_settings_module.read_settings(
        scope="agent",
        paths=["resources.skillIds"],
        runtime=_authenticated_runtime(agent_id=_AGENT_ID),
    )

    assert result.values[0].value == ["skill-1"]
    database.get_skills.assert_awaited_once_with(_AGENT_ID)
    database.get_knowledge_bases.assert_not_awaited()
    database.get_artifacts.assert_not_awaited()


async def test_non_admin_cannot_read_prompt_builder_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    get_database = AsyncMock()
    monkeypatch.setattr(read_settings_module, "get_is_tenant_admin", lambda: False)
    monkeypatch.setattr(read_settings_module, "get_database", get_database)

    with pytest.raises(ToolError, match="Tenant admin permission is required to read prompts.blockIds"):
        await read_settings_module.read_settings(
            scope="agent",
            paths=["prompts.blockIds"],
            runtime=_authenticated_runtime(agent_id=_AGENT_ID),
        )

    get_database.assert_not_awaited()


async def test_tenant_admin_can_read_prompt_builder_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    database = _database(_agent())
    prompt_row = object()
    prompt_service = SimpleNamespace(
        get_tenant_prompt_config=AsyncMock(return_value=prompt_row),
        to_runtime_config=Mock(
            return_value={
                "block_ids": ["soul", "role"],
                "configuration_source": "user",
                "revision": 4,
            }
        ),
    )
    monkeypatch.setattr(read_settings_module, "get_is_tenant_admin", lambda: True)
    monkeypatch.setattr(read_settings_module, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(
        read_settings_module,
        "get_prompt_config_service",
        AsyncMock(return_value=prompt_service),
    )

    result = await read_settings_module.read_settings(
        scope="agent",
        paths=["prompts.blockIds", "prompts.configurationSource", "prompts.revision"],
        runtime=_authenticated_runtime(agent_id=_AGENT_ID),
    )

    assert result.model_dump(mode="python")["values"] == [
        {"path": "prompts.blockIds", "value": ["soul", "role"]},
        {"path": "prompts.configurationSource", "value": "user"},
        {"path": "prompts.revision", "value": 4},
    ]
    prompt_service.get_tenant_prompt_config.assert_awaited_once_with(agent_id=_AGENT_ID)
    prompt_service.to_runtime_config.assert_called_once_with(prompt_row)


@pytest.mark.parametrize("is_tenant_admin", [False, True])
async def test_inactive_agents_are_not_readable(
    monkeypatch: pytest.MonkeyPatch,
    is_tenant_admin: bool,
) -> None:
    database = _database(_agent(is_active=False))
    monkeypatch.setattr(read_settings_module, "get_is_tenant_admin", lambda: is_tenant_admin)
    monkeypatch.setattr(read_settings_module, "get_database", AsyncMock(return_value=database))

    with pytest.raises(ToolError, match="Agent not found or unavailable"):
        await read_settings_module.read_settings(
            scope="agent",
            paths=["response.voice"],
            runtime=_authenticated_runtime(agent_id=_AGENT_ID),
        )


async def test_schema_states_which_scope_each_selector_applies_to() -> None:
    """Fails when the provider-facing read_settings schema stops stating the scope agent_id/sections/paths need."""
    properties = read_settings_module.read_settings.get().get_tool_definition()["function"]["parameters"]["properties"]

    assert {name: properties[name]["description"] for name in ("scope", "agent_id", "sections", "paths")} == {
        "scope": "Select current-user application settings or active-agent configuration.",
        "agent_id": (
            "Exact active-agent ID. Agent scope defaults to the executing agent ID. "
            "Only valid when scope is 'agent'; otherwise omit it or pass null."
        ),
        "sections": (
            "One to three exact section names. Omit with paths. "
            "Only valid when scope is one of 'user', 'agent'; otherwise omit it or pass null."
        ),
        "paths": (
            "One to eight exact paths learned from a prior section read. Omit with sections. "
            "Only valid when scope is one of 'user', 'agent'; otherwise omit it or pass null."
        ),
    }


@pytest.mark.parametrize(
    "arguments",
    [
        {"agent_id": _AGENT_ID},
        {"sections": ["general"]},
        {"paths": ["general.showReasoning"]},
        {"scope": "user", "agent_id": _AGENT_ID},
    ],
)
async def test_selectors_outside_their_scope_are_rejected_at_the_tool_boundary(arguments: dict[str, object]) -> None:
    """Fails when a selector without its scope gets past argument validation (mocked eval tools included)."""
    with pytest.raises(ToolValidationError) as exc_info:
        read_settings_module.read_settings.get().validate_parameters(arguments)

    assert [error["error_type"] for error in exc_info.value.details["validation_errors"]] == ["value_error"]


@pytest.mark.parametrize(
    ("scope", "agent_id", "sections", "paths", "error"),
    [
        ("user", None, ["general"], ["general.showReasoning"], "either sections or paths"),
        ("user", None, [], None, "sections must contain between 1 and 3 items"),
        ("user", None, ["general", "general"], None, "sections must not contain duplicates"),
        ("user", None, ["response"], None, "Unknown user settings section: response"),
        ("user", None, None, [], "paths must contain between 1 and 8 items"),
        (
            "user",
            None,
            None,
            ["general.showReasoning", "general.showReasoning"],
            "paths must not contain duplicates",
        ),
        ("user", None, None, ["general.unknown"], "Unknown user settings path: general.unknown"),
        ("agent", None, ["general"], None, "Unknown agent settings section: general"),
        (
            "agent",
            None,
            None,
            ["model.maxConversationMessages"],
            "Unknown agent settings path: model.maxConversationMessages",
        ),
        ("agent", None, None, ["response.unknown"], "Unknown agent settings path: response.unknown"),
    ],
)
async def test_rejects_ambiguous_or_unknown_selectors(
    scope,
    agent_id,
    sections,
    paths,
    error: str,
) -> None:
    with pytest.raises(ToolError, match=error):
        await read_settings_module.read_settings(
            scope=scope,
            agent_id=agent_id,
            sections=sections,
            paths=paths,
            runtime=_authenticated_runtime(),
        )


async def test_agent_values_require_explicit_or_executing_agent_id() -> None:
    with pytest.raises(ToolError, match="agent scope requires agent_id"):
        await read_settings_module.read_settings(
            scope="agent",
            paths=["response.voice"],
            runtime=_authenticated_runtime(),
        )


async def test_requires_runtime_user_context() -> None:
    with pytest.raises(ToolError, match="read_settings requires user_id context"):
        await read_settings_module.read_settings(runtime=_runtime())


async def test_wraps_user_settings_read_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    settings_service = SimpleNamespace(get_settings=AsyncMock(side_effect=RuntimeError("database unavailable")))
    monkeypatch.setattr(
        read_settings_module,
        "get_settings_service",
        AsyncMock(return_value=settings_service),
    )

    with pytest.raises(ToolError, match="Unable to read current settings"):
        await read_settings_module.read_settings(
            scope="user",
            sections=["general"],
            runtime=_authenticated_runtime(),
        )


async def test_wraps_agent_settings_read_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    database = _database(_agent())
    database.get_skills.side_effect = RuntimeError("database unavailable")
    monkeypatch.setattr(read_settings_module, "get_database", AsyncMock(return_value=database))

    with pytest.raises(ToolError, match="Unable to read agent settings"):
        await read_settings_module.read_settings(
            scope="agent",
            paths=["resources.skillIds"],
            runtime=_authenticated_runtime(agent_id=_AGENT_ID),
        )


async def test_tool_contract_is_read_only_user_authenticated_and_context_bounded() -> None:
    registered = read_settings_module.read_settings.get()

    assert registered.name == "read_settings"
    assert registered.auth == "user"
    assert registered.approval_config is None
    assert registered.supports_async is False
    assert registered.evictable is True
    assert registered.cache == "never"
    assert registered.args_schema is not None

    schema = registered.args_schema.model_json_schema()
    assert set(schema["properties"]["scope"]["anyOf"][0]["enum"]) == {"user", "agent"}
    assert schema["properties"]["agent_id"]["anyOf"][0]["maxLength"] == 128
    assert schema["properties"]["sections"]["anyOf"][0]["maxItems"] == 3
    assert schema["properties"]["paths"]["anyOf"][0]["maxItems"] == 8
    with pytest.raises(ValidationError):
        registered.args_schema.model_validate({"sections": []})
    with pytest.raises(ValidationError):
        registered.args_schema.model_validate({"paths": ["general.showReasoning"] * 9})


async def test_user_section_registry_matches_canonical_settings_contract() -> None:
    assert tuple(SETTINGS_SECTION_MODELS) == read_settings_module._USER_SETTINGS_SECTIONS
    assert {
        f"{section}.{field.alias or field_name}"
        for section, section_model in SETTINGS_SECTION_MODELS.items()
        for field_name, field in section_model.model_fields.items()
    } == read_settings_module._USER_SETTING_PATHS


async def test_agent_registry_covers_agent_owned_configuration_domains() -> None:
    assert read_settings_module._AGENT_SETTING_PATHS_BY_SECTION["response"] == (
        "response.voice",
        "response.style",
        "response.verbosity",
    )
    assert set(read_settings_module._AGENT_SETTING_PATHS_BY_SECTION["resources"]) == {
        "resources.toolIds",
        "resources.knowledgeBaseIds",
        "resources.skillIds",
        "resources.artifactIds",
    }
    assert set(read_settings_module._AGENT_SETTING_PATHS_BY_SECTION["prompts"]) >= (
        read_settings_module._AGENT_ADMIN_ONLY_PATHS
    )


async def test_tool_is_seeded_only_to_main_and_resource_author_agents() -> None:
    consumers = {
        agent_name for agent_name, tool_names in SYSTEM_AGENT_TOOL_DEFAULTS.items() if "read_settings" in tool_names
    }

    assert consumers == {MAIN_AGENT_NAME, "ResourceAuthorAgent"}
