"""Unit tests for the approval-gated ``edit_settings`` tool."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from pydantic import ValidationError
import pytest

from agents.tool_defaults import SYSTEM_AGENT_TOOL_DEFAULTS
from config.settings import MAIN_AGENT_NAME
from framework.context.tool_context import clear_context, set_knowledge_bases
from framework.exceptions import ToolError, ToolValidationError
from framework.models.agent_models import AgentConfig
from framework.models.enums import ExecutionType
from framework.services.prompt_config_service import PromptConfigRevisionConflict
from framework.services.settings_service import DEFAULT_SETTINGS, SettingsPatch
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id
from tools.settings import edit_settings as edit_settings_module, read_settings as read_settings_module

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_AGENT_ID = "11111111-1111-4111-8111-111111111111"
_TOOL_ID = "22222222-2222-4222-8222-222222222222"
_KB_ID = "33333333-3333-4333-8333-333333333333"
_SKILL_ID = "44444444-4444-4444-8444-444444444444"
_ARTIFACT_ID = "55555555-5555-4555-8555-555555555555"


def _runtime(*, user_id: str | None = None, agent_id: str | None = None):
    return build_tool_runtime_context(
        call_id="call_edit_settings",
        tenant_id="tenant-a",
        user_id=user_id,
        agent_id=agent_id,
    )


def _authenticated_runtime(*, agent_id: str | None = None):
    return _runtime(
        user_id=canonical_test_user_id("auth0|settings-editor"),
        agent_id=agent_id,
    )


def _change(path: str, value: object) -> edit_settings_module.EditSettingChange:
    return edit_settings_module.EditSettingChange.model_validate({"path": path, "value": value})


def _agent(
    *,
    is_active: bool = True,
    is_system_agent: bool = False,
    name: str = "ConfiguredAgent",
) -> AgentConfig:
    return AgentConfig(
        id=_AGENT_ID,
        name=name,
        description="Handles configured work",
        icon="bolt",
        icon_type="system",
        is_active=is_active,
        is_system_agent=is_system_agent,
        metadata={"icon_color": "blue", "retained": True},
        voice="efficient",
        style="step-by-step",
        verbosity="low",
        max_turns=12,
        additional_context={"region": "emea"},
    )


def _database(agent: AgentConfig | None = None) -> tuple[SimpleNamespace, AsyncMock]:
    session = SimpleNamespace(commit=AsyncMock())

    @asynccontextmanager
    async def async_session_factory() -> AsyncIterator[SimpleNamespace]:
        yield session

    database = SimpleNamespace(
        get_agent=AsyncMock(return_value=agent),
        get_knowledge_bases=AsyncMock(return_value=[_KB_ID]),
        get_skills=AsyncMock(return_value=[_SKILL_ID]),
        get_artifacts=AsyncMock(return_value=[_ARTIFACT_ID]),
        update_agent_configuration_in_session=AsyncMock(return_value=agent),
        async_session_factory=async_session_factory,
    )
    return database, session.commit


async def test_tool_contract_requires_framework_approval_and_has_no_confirmation_argument() -> None:
    registered = edit_settings_module.edit_settings.get()

    assert registered.name == "edit_settings"
    assert registered.auth == "user"
    assert registered.approval_config is not None
    assert registered.approval_config.enabled is True
    assert registered.cache == "never"
    assert registered.args_schema is not None

    schema = registered.args_schema.model_json_schema()
    assert schema["properties"]["changes"]["minItems"] == 1
    assert schema["properties"]["changes"]["maxItems"] == 8
    assert set(schema["properties"]) == {"scope", "changes", "agent_id", "expected_revision"}
    assert "confirm" not in " ".join(schema["properties"]).lower()


async def test_explicit_kb_selection_does_not_impersonate_scope_authority() -> None:
    set_knowledge_bases([_KB_ID])
    try:
        authorizer = await edit_settings_module.runtime_knowledge_base_assignment_authorizer()
        row = SimpleNamespace(id=_KB_ID, owner_provider="xplor", owner_scope_type="account", owner_scope_id="airport")
        session = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(all=lambda: [row])))
        authorization = await authorizer([_KB_ID], session)
    finally:
        clear_context()

    assert authorization.readable_ids == frozenset()
    assert authorization.manageable_ids == frozenset()


async def test_agent_id_schema_states_it_applies_only_to_the_agent_scope() -> None:
    """Fails when the provider-facing agent_id property stops stating the scope it is valid for."""
    parameters = edit_settings_module.edit_settings.get().get_tool_definition()["function"]["parameters"]

    assert parameters["properties"]["agent_id"] == {
        "maxLength": 128,
        "minLength": 1,
        "type": ["string", "null"],
        "default": None,
        "description": (
            "Exact active-agent ID. Agent scope defaults to the executing agent ID. "
            "Only valid when scope is 'agent'; otherwise omit it or pass null."
        ),
    }


async def test_agent_id_outside_agent_scope_is_rejected_at_the_tool_boundary() -> None:
    """Fails when a user-scope edit carrying agent_id gets past argument validation (mocked eval tools included)."""
    arguments = {"scope": "user", "changes": [{"path": "general.showReasoning", "value": False}], "agent_id": _AGENT_ID}

    with pytest.raises(ToolValidationError) as exc_info:
        edit_settings_module.edit_settings.get().validate_parameters(arguments)

    assert [error["error_type"] for error in exc_info.value.details["validation_errors"]] == ["value_error"]


async def test_editable_paths_are_visible_through_read_settings_but_read_only_paths_stay_excluded() -> None:
    read_user_paths = set(read_settings_module._USER_SETTING_PATHS)
    read_agent_paths = {
        path for paths in read_settings_module._AGENT_SETTING_PATHS_BY_SECTION.values() for path in paths
    }

    assert read_user_paths >= edit_settings_module._USER_EDITABLE_PATHS
    assert read_agent_paths >= edit_settings_module._AGENT_EDITABLE_PATHS
    assert {
        "model.keepMessages",
        "prompts.promptChipsSource",
        "prompts.configurationSource",
        "prompts.revision",
    }.isdisjoint(edit_settings_module._AGENT_EDITABLE_PATHS)


async def test_reflection_model_settings_accept_null_to_restore_tenant_inheritance() -> None:
    change = _change("model.reflectionModel", None)

    assert change.value is None
    updates, resources = edit_settings_module._agent_updates(_agent(), [change])
    assert updates == {"reflection_model": None}
    assert resources == {}


async def test_tool_is_seeded_only_to_main_agent() -> None:
    consumers = {
        agent_name for agent_name, tool_names in SYSTEM_AGENT_TOOL_DEFAULTS.items() if "edit_settings" in tool_names
    }

    assert consumers == {MAIN_AGENT_NAME}


async def test_user_scope_updates_only_authenticated_users_canonical_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = canonical_test_user_id("auth0|settings-editor")
    updated = deepcopy(DEFAULT_SETTINGS)
    updated["general"]["showReasoning"] = False
    updated["appearance"]["chatBackgroundCss"] = "linear-gradient(red, blue)"
    updated["personalization"].update({"nickname": "Ace", "role": "Head of Sales", "location": "Austin"})
    update_settings = AsyncMock(return_value=updated)
    service = SimpleNamespace(update_settings=update_settings)
    get_database = AsyncMock()
    monkeypatch.setattr(edit_settings_module, "get_settings_service", AsyncMock(return_value=service))
    monkeypatch.setattr(edit_settings_module, "get_database", get_database)

    result = await edit_settings_module.edit_settings(
        scope="user",
        changes=[
            _change("general.showReasoning", False),
            _change("appearance.chatBackgroundCss", "linear-gradient(red, blue)"),
            _change("personalization.nickname", "Ace"),
            _change("personalization.role", "Head of Sales"),
            _change("personalization.location", "Austin"),
        ],
        runtime=_runtime(user_id=user_id),
    )

    assert result.model_dump(mode="python") == {
        "mode": "updated",
        "scope": "user",
        "values": [
            {"path": "general.showReasoning", "value": False},
            {"path": "appearance.chatBackgroundCss", "value": "linear-gradient(red, blue)"},
            {"path": "personalization.nickname", "value": "Ace"},
            {"path": "personalization.role", "value": "Head of Sales"},
            {"path": "personalization.location", "value": "Austin"},
        ],
    }
    update_settings.assert_awaited_once()
    assert update_settings.await_args.args[0] == user_id
    patch = update_settings.await_args.args[1]
    assert isinstance(patch, SettingsPatch)
    assert patch.to_update_dict() == {
        "general": {"showReasoning": False},
        "appearance": {"chatBackgroundCss": "linear-gradient(red, blue)"},
        "personalization": {"nickname": "Ace", "role": "Head of Sales", "location": "Austin"},
    }
    get_database.assert_not_awaited()


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("general.showReasoning", 1),
        ("general.titleRegenerationInterval", True),
        ("response.voice", "invented"),
        ("model.maxTurns", 0),
        ("model.enableReflection", 1),
        ("resources.toolIds", ["not-a-uuid"]),
        ("resources.toolIds", [_TOOL_ID, _TOOL_ID]),
        ("prompts.promptChips", "not-a-list"),
    ],
)
async def test_change_values_are_strictly_validated_before_execution(path: str, value: object) -> None:
    with pytest.raises(ValidationError):
        _change(path, value)


@pytest.mark.parametrize(
    ("scope", "changes", "agent_id", "expected_revision", "message"),
    [
        ("user", [("response.voice", "professional")], None, None, "not editable in the user scope"),
        ("agent", [("general.showReasoning", False)], None, None, "not editable in the agent scope"),
        (
            "agent",
            [("prompts.blockIds", ["role"]), ("response.voice", "professional")],
            None,
            2,
            "must be updated by itself",
        ),
        ("agent", [("prompts.blockIds", ["role"])], None, None, "expected_revision"),
        ("agent", [("response.voice", "professional")], None, 2, "only valid when updating"),
    ],
)
async def test_request_rejects_cross_scope_and_non_atomic_shapes(
    scope: str,
    changes: list[tuple[str, object]],
    agent_id: str | None,
    expected_revision: int | None,
    message: str,
) -> None:
    with pytest.raises(ToolError, match=message):
        await edit_settings_module.edit_settings(
            scope=scope,
            changes=[_change(path, value) for path, value in changes],
            agent_id=agent_id,
            expected_revision=expected_revision,
            runtime=_authenticated_runtime(agent_id=_AGENT_ID),
        )


async def test_request_rejects_duplicate_paths() -> None:
    with pytest.raises(ToolError, match="duplicate paths"):
        await edit_settings_module.edit_settings(
            scope="user",
            changes=[
                _change("general.showReasoning", False),
                _change("general.showReasoning", True),
            ],
            runtime=_authenticated_runtime(),
        )


async def test_agent_scope_requires_tenant_admin_before_database_access(monkeypatch: pytest.MonkeyPatch) -> None:
    get_database = AsyncMock()
    monkeypatch.setattr(edit_settings_module, "get_is_tenant_admin", lambda: False)
    monkeypatch.setattr(edit_settings_module, "get_database", get_database)

    with pytest.raises(ToolError, match="Tenant admin permission"):
        await edit_settings_module.edit_settings(
            scope="agent",
            changes=[_change("response.voice", "professional")],
            runtime=_authenticated_runtime(agent_id=_AGENT_ID),
        )

    get_database.assert_not_awaited()


async def test_user_scope_cannot_change_shared_tenant_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edit_settings_module.extension_registry, "uses_tenant_chat_settings", lambda: True)
    load_service = AsyncMock()
    monkeypatch.setattr(edit_settings_module, "get_settings_service", load_service)
    with pytest.raises(ToolError, match="Chat settings are shared by this tenant"):
        await edit_settings_module.edit_settings(
            scope="user", changes=[_change("general.showReasoning", False)], runtime=_authenticated_runtime()
        )
    load_service.assert_not_awaited()


async def test_agent_scope_requires_an_exact_active_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edit_settings_module, "get_is_tenant_admin", lambda: True)

    with pytest.raises(ToolError, match="requires agent_id"):
        await edit_settings_module.edit_settings(
            scope="agent",
            changes=[_change("response.voice", "professional")],
            runtime=_authenticated_runtime(),
        )

    database, _commit = _database(_agent(is_active=False))
    monkeypatch.setattr(edit_settings_module, "get_database", AsyncMock(return_value=database))
    with pytest.raises(ToolError, match="not found or unavailable"):
        await edit_settings_module.edit_settings(
            scope="agent",
            changes=[_change("response.voice", "professional")],
            runtime=_authenticated_runtime(agent_id=_AGENT_ID),
        )


async def test_agent_core_changes_commit_once_and_audit_exact_values(monkeypatch: pytest.MonkeyPatch) -> None:
    before_agent = _agent()
    updated_agent = before_agent.model_copy(update={"voice": "professional", "max_turns": 20})
    database, commit = _database(before_agent)
    database.update_agent_configuration_in_session.return_value = updated_agent
    invalidate = AsyncMock()
    audit = AsyncMock()
    monkeypatch.setattr(edit_settings_module, "get_is_tenant_admin", lambda: True)
    monkeypatch.setattr(edit_settings_module, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(edit_settings_module, "_invalidate_agent_runtime", invalidate)
    monkeypatch.setattr(edit_settings_module, "_record_agent_settings_audit", audit)

    result = await edit_settings_module.edit_settings(
        scope="agent",
        changes=[_change("response.voice", "professional"), _change("model.maxTurns", 20)],
        runtime=_authenticated_runtime(agent_id=_AGENT_ID),
    )

    assert result.model_dump(mode="python") == {
        "mode": "updated",
        "scope": "agent",
        "agent_id": _AGENT_ID,
        "agent_name": "ConfiguredAgent",
        "values": [
            {"path": "response.voice", "value": "professional"},
            {"path": "model.maxTurns", "value": 20},
        ],
    }
    database.update_agent_configuration_in_session.assert_awaited_once()
    assert database.update_agent_configuration_in_session.await_args.args[2] == {
        "voice": "professional",
        "max_turns": 20,
    }
    commit.assert_awaited_once()
    invalidate.assert_awaited_once_with(_AGENT_ID, tools=False)
    audit.assert_awaited_once()
    assert audit.await_args.kwargs["before"] == {"response.voice": "efficient", "model.maxTurns": 12}
    assert audit.await_args.kwargs["after"] == {"response.voice": "professional", "model.maxTurns": 20}


async def test_non_main_system_agent_restricts_edits_to_existing_reflection_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system_agent = _agent(is_system_agent=True, name="ResearchAgent")
    database, commit = _database(system_agent)
    monkeypatch.setattr(edit_settings_module, "get_is_tenant_admin", lambda: True)
    monkeypatch.setattr(edit_settings_module, "get_database", AsyncMock(return_value=database))

    with pytest.raises(ToolError, match="Cannot edit this system agent setting"):
        await edit_settings_module.edit_settings(
            scope="agent",
            changes=[_change("response.voice", "professional")],
            runtime=_authenticated_runtime(agent_id=_AGENT_ID),
        )

    database.update_agent_configuration_in_session.assert_not_awaited()
    commit.assert_not_awaited()


async def test_resource_changes_have_bounded_validation_and_one_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        edit_settings_module, "runtime_visible_knowledge_base_scope", AsyncMock(side_effect=lambda ids: ids)
    )
    before_agent = _agent()
    database, commit = _database(before_agent)
    database.update_agent_configuration_in_session.return_value = before_agent
    get_tool_assignments = AsyncMock(
        return_value={_AGENT_ID: SimpleNamespace(tool_ids=("existing-tool",))},
    )
    validate_tools = AsyncMock(return_value=[_TOOL_ID])
    retained_foreign_kb_id = "66666666-6666-4666-8666-666666666666"
    validate_kbs = AsyncMock(side_effect=[[_KB_ID, retained_foreign_kb_id], [_KB_ID]])
    validate_skills = AsyncMock(return_value=[_SKILL_ID])
    validate_artifacts = AsyncMock(return_value=[_ARTIFACT_ID])
    resolve_snapshot = AsyncMock(return_value=([_TOOL_ID, "required-tool"], True))
    invalidate = AsyncMock()
    audit = AsyncMock()
    monkeypatch.setattr(edit_settings_module, "get_is_tenant_admin", lambda: True)
    monkeypatch.setattr(edit_settings_module, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(edit_settings_module, "get_active_agent_tool_assignments", get_tool_assignments)
    monkeypatch.setattr(edit_settings_module, "validate_tool_ids", validate_tools)
    monkeypatch.setattr(edit_settings_module, "validate_knowledge_base_ids", validate_kbs)
    monkeypatch.setattr(edit_settings_module, "validate_skill_ids", validate_skills)
    monkeypatch.setattr(edit_settings_module, "validate_artifact_ids", validate_artifacts)
    monkeypatch.setattr(edit_settings_module, "resolve_agent_tool_snapshot", resolve_snapshot)
    monkeypatch.setattr(edit_settings_module, "_invalidate_agent_runtime", invalidate)
    monkeypatch.setattr(edit_settings_module, "_record_agent_settings_audit", audit)

    result = await edit_settings_module.edit_settings(
        scope="agent",
        changes=[
            _change("resources.toolIds", [_TOOL_ID]),
            _change("resources.knowledgeBaseIds", [_KB_ID]),
            _change("resources.skillIds", [_SKILL_ID]),
            _change("resources.artifactIds", [_ARTIFACT_ID]),
        ],
        runtime=_authenticated_runtime(agent_id=_AGENT_ID),
    )

    assert result.model_dump(mode="python")["values"] == [
        {"path": "resources.toolIds", "value": [_TOOL_ID, "required-tool"]},
        {"path": "resources.knowledgeBaseIds", "value": [_KB_ID]},
        {"path": "resources.skillIds", "value": [_SKILL_ID]},
        {"path": "resources.artifactIds", "value": [_ARTIFACT_ID]},
    ]
    get_tool_assignments.assert_awaited_once_with(database, [_AGENT_ID])
    database.get_knowledge_bases.assert_awaited_once_with(_AGENT_ID)
    database.get_skills.assert_awaited_once_with(_AGENT_ID)
    database.get_artifacts.assert_awaited_once_with(_AGENT_ID)
    validate_tools.assert_awaited_once()
    assert validate_kbs.await_count == 2
    assert validate_kbs.await_args_list[1].args[1] == [_KB_ID]
    validate_skills.assert_awaited_once()
    validate_artifacts.assert_awaited_once()
    resolve_snapshot.assert_awaited_once()
    database.update_agent_configuration_in_session.assert_awaited_once()
    assert database.update_agent_configuration_in_session.await_args.kwargs == {
        "tool_ids": [_TOOL_ID, "required-tool"],
        "kb_ids": [_KB_ID],
        "skill_ids": [_SKILL_ID],
        "artifact_ids": [_ARTIFACT_ID],
        "preserve_existing_tool_sources": True,
    }
    commit.assert_awaited_once()
    invalidate.assert_awaited_once_with(_AGENT_ID, tools=True)
    audit.assert_awaited_once()


async def test_kb_edit_reports_retained_assignment_outside_run_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    retained_kb_id = "66666666-6666-4666-8666-666666666666"
    database, _commit = _database(_agent())
    database.get_knowledge_bases.return_value = [_KB_ID, retained_kb_id]
    database.update_agent_configuration_in_session.return_value = _agent()
    validate_kbs = AsyncMock(side_effect=[[retained_kb_id], [retained_kb_id]])
    audit = AsyncMock()
    monkeypatch.setattr(edit_settings_module, "get_is_tenant_admin", lambda: True)
    monkeypatch.setattr(edit_settings_module, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(edit_settings_module, "validate_knowledge_base_ids", validate_kbs)
    monkeypatch.setattr(edit_settings_module, "resolve_agent_tool_snapshot", AsyncMock(return_value=([], False)))
    monkeypatch.setattr(
        edit_settings_module,
        "runtime_visible_knowledge_base_scope",
        AsyncMock(side_effect=lambda kb_ids: kb_ids),
    )
    monkeypatch.setattr(edit_settings_module, "runtime_visible_knowledge_base_ids", lambda kb_ids: kb_ids)
    monkeypatch.setattr(edit_settings_module, "_invalidate_agent_runtime", AsyncMock())
    monkeypatch.setattr(edit_settings_module, "_record_agent_settings_audit", audit)

    set_knowledge_bases([_KB_ID])
    try:
        result = await edit_settings_module.edit_settings(
            scope="agent",
            changes=[_change("resources.knowledgeBaseIds", [])],
            runtime=_authenticated_runtime(agent_id=_AGENT_ID),
        )
    finally:
        clear_context()

    assert result.model_dump(mode="python")["values"] == [
        {"path": "resources.knowledgeBaseIds", "value": [retained_kb_id]},
    ]
    assert audit.await_args.kwargs["before"] == {"resources.knowledgeBaseIds": [_KB_ID, retained_kb_id]}
    assert audit.await_args.kwargs["after"] == {"resources.knowledgeBaseIds": [retained_kb_id]}


async def test_single_resource_change_does_not_load_or_validate_unselected_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = _agent()
    database, _commit = _database(agent)
    database.update_agent_configuration_in_session.return_value = agent
    get_tool_assignments = AsyncMock(return_value={_AGENT_ID: SimpleNamespace(tool_ids=())})
    validate_tools = AsyncMock(return_value=[_TOOL_ID])
    validate_kbs = AsyncMock()
    validate_skills = AsyncMock()
    validate_artifacts = AsyncMock()
    monkeypatch.setattr(edit_settings_module, "get_is_tenant_admin", lambda: True)
    monkeypatch.setattr(edit_settings_module, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(edit_settings_module, "get_active_agent_tool_assignments", get_tool_assignments)
    monkeypatch.setattr(edit_settings_module, "validate_tool_ids", validate_tools)
    monkeypatch.setattr(edit_settings_module, "validate_knowledge_base_ids", validate_kbs)
    monkeypatch.setattr(edit_settings_module, "validate_skill_ids", validate_skills)
    monkeypatch.setattr(edit_settings_module, "validate_artifact_ids", validate_artifacts)
    monkeypatch.setattr(
        edit_settings_module, "resolve_agent_tool_snapshot", AsyncMock(return_value=([_TOOL_ID], False))
    )
    monkeypatch.setattr(edit_settings_module, "_invalidate_agent_runtime", AsyncMock())
    monkeypatch.setattr(edit_settings_module, "_record_agent_settings_audit", AsyncMock())

    await edit_settings_module.edit_settings(
        scope="agent",
        changes=[_change("resources.toolIds", [_TOOL_ID])],
        runtime=_authenticated_runtime(agent_id=_AGENT_ID),
    )

    get_tool_assignments.assert_awaited_once()
    validate_tools.assert_awaited_once()
    database.get_knowledge_bases.assert_not_awaited()
    database.get_skills.assert_not_awaited()
    database.get_artifacts.assert_not_awaited()
    validate_kbs.assert_not_awaited()
    validate_skills.assert_not_awaited()
    validate_artifacts.assert_not_awaited()


async def test_prompt_composition_uses_revision_checked_publication(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _agent()
    database, commit = _database(agent)
    runtime_agent = SimpleNamespace(role=ExecutionType.AGENT)
    registry = SimpleNamespace(get_agent_by_id=AsyncMock(return_value=runtime_agent))
    before_row = SimpleNamespace(custom_instructions=None)
    persisted = SimpleNamespace(revision=4, block_ids=["role", "company_context"])
    prompt_service = SimpleNamespace(
        get_tenant_prompt_config=AsyncMock(return_value=before_row),
        publish_tenant_prompt_config=AsyncMock(return_value=persisted),
        to_runtime_config=Mock(
            side_effect=[
                {"block_ids": ["role"], "revision": 3},
                {"block_ids": ["role", "company_context"], "revision": 4},
            ]
        ),
    )
    audit = AsyncMock()
    monkeypatch.setattr(edit_settings_module, "get_is_tenant_admin", lambda: True)
    monkeypatch.setattr(edit_settings_module, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(edit_settings_module.shared_registry, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(edit_settings_module, "build_agent_prompt_catalog", AsyncMock(return_value=["catalog"]))
    monkeypatch.setattr(edit_settings_module, "project_prompt_block_ids", Mock())
    monkeypatch.setattr(edit_settings_module, "get_prompt_config_service", AsyncMock(return_value=prompt_service))
    monkeypatch.setattr(edit_settings_module, "_record_agent_settings_audit", audit)

    result = await edit_settings_module.edit_settings(
        scope="agent",
        changes=[_change("prompts.blockIds", ["role", "company_context"])],
        expected_revision=3,
        runtime=_authenticated_runtime(agent_id=_AGENT_ID),
    )

    assert result.model_dump(mode="python") == {
        "mode": "updated",
        "scope": "agent",
        "agent_id": _AGENT_ID,
        "agent_name": "ConfiguredAgent",
        "values": [{"path": "prompts.blockIds", "value": ["role", "company_context"]}],
        "revision": 4,
    }
    prompt_service.publish_tenant_prompt_config.assert_awaited_once_with(
        agent_id=_AGENT_ID,
        agent_name="ConfiguredAgent",
        role="agent",
        block_ids=["role", "company_context"],
        custom_instructions=None,
        actor_user_id=canonical_test_user_id("auth0|settings-editor"),
        expected_revision=3,
        block_mutations=[],
    )
    audit.assert_awaited_once()
    database.update_agent_configuration_in_session.assert_not_awaited()
    commit.assert_not_awaited()


async def test_prompt_revision_conflict_returns_current_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _agent()
    database, _commit = _database(agent)
    registry = SimpleNamespace(get_agent_by_id=AsyncMock(return_value=SimpleNamespace(role=ExecutionType.AGENT)))
    prompt_service = SimpleNamespace(
        get_tenant_prompt_config=AsyncMock(return_value=SimpleNamespace(custom_instructions=None)),
        publish_tenant_prompt_config=AsyncMock(
            side_effect=PromptConfigRevisionConflict(7, resource_id=_AGENT_ID),
        ),
    )
    monkeypatch.setattr(edit_settings_module, "get_is_tenant_admin", lambda: True)
    monkeypatch.setattr(edit_settings_module, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(edit_settings_module.shared_registry, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(edit_settings_module, "build_agent_prompt_catalog", AsyncMock(return_value=[]))
    monkeypatch.setattr(edit_settings_module, "project_prompt_block_ids", Mock())
    monkeypatch.setattr(edit_settings_module, "get_prompt_config_service", AsyncMock(return_value=prompt_service))

    with pytest.raises(ToolError, match="current revision: 7"):
        await edit_settings_module.edit_settings(
            scope="agent",
            changes=[_change("prompts.blockIds", ["role"])],
            expected_revision=3,
            runtime=_authenticated_runtime(agent_id=_AGENT_ID),
        )


async def test_user_context_is_required() -> None:
    with pytest.raises(ToolError, match="requires user_id context"):
        await edit_settings_module.edit_settings(
            scope="user",
            changes=[_change("general.showReasoning", False)],
            runtime=_runtime(),
        )
