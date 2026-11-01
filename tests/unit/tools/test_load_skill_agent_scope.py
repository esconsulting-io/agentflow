"""Tests for ``tools.internal.load_skill`` agent scoping.

The catalog-level ``available_skills`` prompt block already shows only
skills bound to the calling agent via ``agent_skills``. The risk is that a
hallucinating or adversarial LLM could call ``load_skill`` with a guessed
kebab-case name (e.g. ``"brand"``, ``"email-drafting"``) and read the
body / files of a sibling agent's skill. ``load_skill`` must intersect the
requested name against the agent's bound catalog before serving content.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.context.tool_context import clear_context, set_runtime_artifact_types, set_skills, set_tools
from framework.exceptions import ToolError, ToolValidationError
from framework.execution.scoped_runtime import apply_runtime_effective_resources_to_request
from framework.skills import Skill
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tools.internal import load_skill as load_skill_module

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _bind_agent_context():
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="t",
        user_id=canonical_test_user_id("u1"),
        agent_id="agent-main",
    )
    set_tools({"load_skill"})
    set_runtime_artifact_types(frozenset())
    yield
    clear_context()


def _skill(
    *,
    id: str,
    name: str,
    body: str = "playbook body",
    required_tools: frozenset[str] = frozenset(),
) -> Skill:
    return Skill(
        id=id,
        name=name,
        description=f"{name} description",
        body=body,
        required_tools=required_tools,
    )


@pytest.mark.parametrize("name", ["account-magazine", "skill-authoring", "tool-authoring", "artifact-authoring"])
async def test_load_skill_returns_body_for_bound_skill(name):
    bound = _skill(id="11111111-2222-3333-4444-555555555555", name=name, body="")
    hydrated = _skill(id=bound.id, name=bound.name, body="playbook body")

    async def _list_skills(*, db, agent_id, scope=None):
        assert agent_id == "agent-main"
        return [bound]

    async def _load_content(self, db, file_path=None):
        return self.body

    with (
        patch.object(load_skill_module, "list_skills", side_effect=_list_skills),
        patch.object(load_skill_module, "get_skill", new=AsyncMock(return_value=hydrated)),
        patch.object(load_skill_module, "get_database", new=AsyncMock(return_value=object())),
        patch.object(Skill, "load_content", _load_content),
    ):
        result = await load_skill_module.load_skill(name)

    assert result == "playbook body"


@pytest.mark.parametrize("disabled", [False, True])
async def test_hq_skill_overlay_keeps_assigned_tenant_skill_loadable(disabled):
    bound = _skill(id="tenant-default-skill", name="gym-studio-report")
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("u1"),
        tenant_name="t",
        runtime_provider="external",
        runtime_scope_path=({"provider": "external", "scopeType": "hq_account", "scopeId": "hq-1"},),
        runtime_context={
            "effectiveConfigDetail": {
                "effectiveResourceBindings": [{"resource_type": "skill", "resource_id": "hq-skill"}],
                "governedResourceTypes": ["skill"],
                "resourceDecisions": [
                    {
                        "version": "v1",
                        "registered": True,
                        "strategy": "catalog",
                        "resource_type": "skill",
                        "resource_id": bound.id if disabled else "hq-skill",
                        "binding_action": "remove" if disabled else "add",
                        "enabled": not disabled,
                        "scope_type": "hq_account",
                        "scope_id": "hq-1",
                    }
                ],
            }
        },
    )
    set_full_context_fixture(
        bearer_token=None, tenant_id="t", user_id=principal.user_id, agent_id="agent-main", auth_principal=principal
    )
    set_tools({"load_skill"})
    set_runtime_artifact_types(frozenset())
    request = SimpleNamespace(knowledge_bases=None, skills=None, artifacts=None)
    apply_runtime_effective_resources_to_request(request, principal)
    if request.skills is not None:
        set_skills(request.skills)

    # Keep the real list_skills intersection and runtime decision checks; only
    # the database boundary and content hydration are stubbed.
    session = AsyncMock()
    row = SimpleNamespace(
        _mapping={
            "id": bound.id,
            "name": bound.name,
            "description": bound.description,
            "body": "",
            "tags": [],
            "required_tools": [],
            "required_artifacts": [],
            "is_available_in_catalog": True,
            "is_registered_to_agent": True,
            "created_by_user_id": None,
            "is_system_skill": False,
            "created_at": None,
            "updated_at": None,
            "revision": 1,
        }
    )

    async def execute(_statement, params):
        if "ids" in params:
            mapped = MagicMock(all=lambda: [{"id": bound.id, "owner_scope": None, "receipts": []}])
            return MagicMock(mappings=lambda: mapped)
        return MagicMock(all=lambda: [row])

    session.execute.side_effect = execute
    db = MagicMock()
    db.async_session_factory.return_value.__aenter__.return_value = session
    hydrated = AsyncMock(return_value=bound)
    with (
        patch.object(load_skill_module, "get_database", AsyncMock(return_value=db)),
        patch.object(load_skill_module, "get_skill", hydrated),
        patch.object(Skill, "load_content", AsyncMock(return_value=bound.body)),
    ):
        if disabled:
            with pytest.raises(ToolError, match="not found in this agent's catalog"):
                await load_skill_module.load_skill(bound.name)
            hydrated.assert_not_awaited()
        else:
            assert await load_skill_module.load_skill(bound.name) == bound.body
            hydrated.assert_awaited_once_with(db, bound.id)
        # An HQ addition cannot grant an unassigned skill to this agent.
        with pytest.raises(ToolError, match="not found in this agent's catalog"):
            await load_skill_module.load_skill("hq-custom-skill")
    assert session.execute.call_args_list[0].args[1] == {"agent_id": "agent-main"}


async def test_load_brand_skill_renders_effective_session_profile_and_assets():
    bound = _skill(id="brand-skill", name="brand", body="tenant-rendered body")

    async def _list_skills(*, db, agent_id, scope=None):
        return [bound]

    with (
        patch.object(load_skill_module, "list_skills", side_effect=_list_skills),
        patch.object(load_skill_module, "get_database", new=AsyncMock(return_value=object())),
        patch.object(
            load_skill_module,
            "render_runtime_brand_skill",
            new=AsyncMock(
                return_value=(
                    "Account brand body",
                    {
                        "references/company-context.md": "Athens Cycle",
                        "references/visual-identity.md": "Logo: https://cdn.example.com/athens.svg",
                    },
                )
            ),
        ),
    ):
        body = await load_skill_module.load_skill("brand")
        visual = await load_skill_module.load_skill(
            "brand",
            file_path="references/visual-identity.md",
        )

    assert body.startswith("Account brand body")
    assert "references/visual-identity.md" in body
    assert visual == "Logo: https://cdn.example.com/athens.svg"


async def test_load_skill_rejects_skill_when_required_tool_is_deselected():
    bound = _skill(
        id="podcast-skill",
        name="podcast-production",
        required_tools=frozenset({"create_podcast_episode"}),
    )
    set_tools({"load_skill"})

    async def _list_skills(*, db, agent_id, scope=None):
        return [bound]

    with (
        patch.object(load_skill_module, "list_skills", side_effect=_list_skills),
        patch.object(load_skill_module, "get_database", new=AsyncMock(return_value=object())),
        pytest.raises(ToolError, match="required tools are not enabled"),
    ):
        await load_skill_module.load_skill("podcast-production")


async def test_load_skill_rejects_missing_runtime_tool_catalog():
    bound = _skill(id="skill", name="account-magazine")
    set_tools(None)

    with (
        patch.object(load_skill_module, "list_skills", new=AsyncMock(return_value=[bound])),
        patch.object(load_skill_module, "get_database", new=AsyncMock(return_value=object())),
        pytest.raises(ToolError, match="requires a resolved runtime tool catalog"),
    ):
        await load_skill_module.load_skill("account-magazine")


async def test_load_skill_returns_required_skill_when_tool_is_selected():
    bound = _skill(
        id="podcast-skill",
        name="podcast-production",
        body="",
        required_tools=frozenset({"create_podcast_episode"}),
    )
    hydrated = _skill(
        id=bound.id,
        name=bound.name,
        body="podcast playbook",
        required_tools=bound.required_tools,
    )
    set_tools({"load_skill", "create_podcast_episode"})

    async def _list_skills(*, db, agent_id, scope=None):
        return [bound]

    async def _load_content(self, db, file_path=None):
        return self.body

    with (
        patch.object(load_skill_module, "list_skills", side_effect=_list_skills),
        patch.object(load_skill_module, "get_skill", new=AsyncMock(return_value=hydrated)),
        patch.object(load_skill_module, "get_database", new=AsyncMock(return_value=object())),
        patch.object(Skill, "load_content", _load_content),
    ):
        result = await load_skill_module.load_skill("podcast-production")

    assert result == "podcast playbook"


async def test_load_skill_rechecks_requirements_after_hydrating_body():
    bound = _skill(id="changing-skill", name="changing-skill", body="")
    hydrated = _skill(
        id=bound.id,
        name=bound.name,
        body="new body",
        required_tools=frozenset({"newly_required_tool"}),
    )

    with (
        patch.object(load_skill_module, "list_skills", new=AsyncMock(return_value=[bound])),
        patch.object(load_skill_module, "get_skill", new=AsyncMock(return_value=hydrated)),
        patch.object(load_skill_module, "get_database", new=AsyncMock(return_value=object())),
        pytest.raises(ToolError, match="requirements changed and are not available"),
    ):
        await load_skill_module.load_skill("changing-skill")


async def test_load_skill_respects_empty_run_scope():
    async def _list_skills(*, db, agent_id, scope=None):
        assert agent_id == "agent-main"
        assert scope == []
        return []

    set_skills([])
    with (
        patch.object(load_skill_module, "list_skills", side_effect=_list_skills),
        patch.object(load_skill_module, "get_database", new=AsyncMock(return_value=object())),
        pytest.raises(ToolError) as exc_info,
    ):
        await load_skill_module.load_skill("account-magazine")

    assert exc_info.value.error_type == "SKILL_LOAD_ERROR"
    message = str(exc_info.value)
    assert "not found in this agent's catalog" in message
    assert "This agent has no skills in its catalog." in message


async def test_load_skill_omitted_run_scope_filters_denied_bound_skill(monkeypatch):
    bound = _skill(id="skill-denied", name="account-magazine")
    monkeypatch.setattr(load_skill_module, "list_skills", AsyncMock(return_value=[bound]))
    monkeypatch.setattr(load_skill_module, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(load_skill_module, "runtime_resource_is_enabled", lambda *_args, **_kwargs: False)

    with pytest.raises(ToolError, match="not found in this agent's catalog"):
        await load_skill_module.load_skill("account-magazine")


async def test_load_skill_rejects_unbound_skill_even_when_active_in_tenant():
    """A skill that exists in the tenant but isn't bound to the calling
    agent must surface as 'not found' — the tool must NOT fall back to a
    tenant-wide lookup once the per-agent intersect misses."""

    async def _list_skills(*, db, agent_id, scope=None):
        assert agent_id == "agent-main"
        return [_skill(id="aaa", name="account-magazine")]

    with (
        patch.object(load_skill_module, "list_skills", side_effect=_list_skills),
        patch.object(load_skill_module, "get_database", new=AsyncMock(return_value=object())),
        pytest.raises(ToolError) as exc_info,
    ):
        await load_skill_module.load_skill("brand")

    assert exc_info.value.error_type == "SKILL_LOAD_ERROR"
    message = str(exc_info.value)
    assert "not found in this agent's catalog" in message
    assert "Available skills: account-magazine" in message
    assert "exact <name> from <available_skills>" in message


async def test_load_skill_not_found_lists_bound_catalog_for_spaced_title():
    """Spaced titles used to die at schema validation; surface the catalog instead."""
    from jsonschema import validate

    schema = load_skill_module.load_skill.get().input_schema_openai
    # Schema must accept the spaced title so the tool body can return the catalog.
    validate({"skill_name": "Keystone Ridge Insurance", "action": "read"}, schema)

    async def _list_skills(*, db, agent_id, scope=None):
        return [
            _skill(id="a", name="email-drafting"),
            _skill(id="b", name="account-magazine"),
        ]

    with (
        patch.object(load_skill_module, "list_skills", side_effect=_list_skills),
        patch.object(load_skill_module, "get_database", new=AsyncMock(return_value=object())),
        pytest.raises(ToolError) as exc_info,
    ):
        await load_skill_module.load_skill("Keystone Ridge Insurance")

    message = str(exc_info.value)
    assert "not found in this agent's catalog" in message
    assert "Available skills: account-magazine, email-drafting" in message


async def test_load_skill_not_found_lists_only_runtime_available_skills():
    unavailable = _skill(
        id="podcast-skill",
        name="podcast-production",
        required_tools=frozenset({"create_podcast_episode"}),
    )
    available = _skill(id="account-skill", name="account-magazine")

    with (
        patch.object(
            load_skill_module,
            "list_skills",
            new=AsyncMock(return_value=[unavailable, available]),
        ),
        patch.object(load_skill_module, "get_database", new=AsyncMock(return_value=object())),
        pytest.raises(ToolError) as exc_info,
    ):
        await load_skill_module.load_skill("missing-skill")

    message = str(exc_info.value)
    assert "Available skills: account-magazine" in message
    assert "podcast-production" not in message


async def test_load_skill_rejects_underscore_or_case_variants_with_catalog():
    """No aliasing: Account_Magazine must fail loudly and list exact catalog names."""

    async def _list_skills(*, db, agent_id, scope=None):
        return [_skill(id="11111111-2222-3333-4444-555555555555", name="account-magazine")]

    with (
        patch.object(load_skill_module, "list_skills", side_effect=_list_skills),
        patch.object(load_skill_module, "get_database", new=AsyncMock(return_value=object())),
        pytest.raises(ToolError) as exc_info,
    ):
        await load_skill_module.load_skill("Account_Magazine")

    message = str(exc_info.value)
    assert "not found in this agent's catalog" in message
    assert "Available skills: account-magazine" in message


async def test_load_skill_miss_does_not_fuzzy_match_substring_catalog_names():
    """Prod hallucination: skill_name='claims' must not soft-match a claims playbook id."""

    async def _list_skills(*, db, agent_id, scope=None):
        return [_skill(id="claims-skill", name="querying-lumon-claims-tables")]

    with (
        patch.object(load_skill_module, "list_skills", side_effect=_list_skills),
        patch.object(load_skill_module, "get_database", new=AsyncMock(return_value=object())),
        pytest.raises(ToolError) as exc_info,
    ):
        await load_skill_module.load_skill("claims")

    message = str(exc_info.value)
    assert "not found in this agent's catalog" in message
    assert "Available skills: querying-lumon-claims-tables" in message


async def test_load_skill_rejects_bound_skill_uuid_and_lists_exact_name():
    bound = _skill(id="11111111-2222-3333-4444-555555555555", name="account-magazine")
    with (
        patch.object(load_skill_module, "list_skills", new=AsyncMock(return_value=[bound])),
        patch.object(load_skill_module, "get_database", new=AsyncMock(return_value=object())),
        pytest.raises(ToolError) as exc_info,
    ):
        await load_skill_module.load_skill(bound.id)

    message = str(exc_info.value)
    assert "not found in this agent's catalog" in message
    assert "Available skills: account-magazine" in message
    assert "exact <name>" in message


async def test_load_skill_refuses_when_no_agent_in_context():
    """Tools always run inside an agent's turn loop — missing agent_id is
    a caller bug we must surface as an error rather than silently leaking
    every tenant skill via an unscoped fallback."""
    clear_context()
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="t",
        user_id=canonical_test_user_id("u1"),
    )  # no agent_id

    with pytest.raises(ToolError) as exc_info:
        await load_skill_module.load_skill("any-skill")

    assert exc_info.value.error_type == "SKILL_LOAD_ERROR"
    assert "agent execution context" in str(exc_info.value)


async def test_load_skill_list_action_uses_bound_skills_files():
    """The ``list`` action must operate on the resolved (bound) skill, not
    a fresh tenant-wide lookup. We assert by stubbing ``list_files`` on the
    Skill instance returned from the bound catalog."""
    bound = _skill(id="bbb", name="account-magazine")

    async def _list_skills(*, db, agent_id, scope=None):
        return [bound]

    async def _list_files(self, db, directory=None):
        return f"files for {self.name}"

    with (
        patch.object(load_skill_module, "list_skills", side_effect=_list_skills),
        patch.object(load_skill_module, "get_database", new=AsyncMock(return_value=object())),
        patch.object(Skill, "list_files", _list_files),
    ):
        result = await load_skill_module.load_skill("account-magazine", action="list")

    assert result == "files for account-magazine"


async def test_load_skill_schema_states_when_query_is_required() -> None:
    """Fails when the provider-facing load_skill schema stops stating that query belongs to action='search'."""
    assert load_skill_module.load_skill.get().get_tool_definition()["function"]["parameters"] == {
        "type": "object",
        "properties": {
            "skill_name": {
                "description": "Exact <name> from the current <available_skills> catalog.",
                "maxLength": load_skill_module.MAX_SKILL_NAME_CHARS,
                "minLength": 1,
                "type": "string",
            },
            "file_path": {
                "maxLength": load_skill_module.MAX_SKILL_FILE_PATH_CHARS,
                "minLength": 1,
                "type": ["string", "null"],
                "default": None,
                "description": (
                    'File path relative to the skill root. If omitted with\naction="read", loads the main body.'
                ),
            },
            "action": {
                "default": "read",
                "description": (
                    'One of "read" (default), "list", or "search".\n'
                    "- read: Load a file's content (body if file_path omitted).\n"
                    "- list: List all files in the skill (or a subdirectory if file_path given).\n"
                    "- search: Search file contents for a query string."
                ),
                "enum": ["read", "list", "search"],
                "type": "string",
            },
            "query": {
                "maxLength": load_skill_module.MAX_SKILL_SEARCH_QUERY_CHARS,
                "minLength": 1,
                "type": ["string", "null"],
                "default": None,
                "description": (
                    "Search term, without leading or trailing whitespace. "
                    "Required when action is 'search'; otherwise omit it or pass null."
                ),
            },
        },
        "required": ["skill_name"],
    }


@pytest.mark.parametrize(
    "arguments",
    [
        {"skill_name": "account-magazine", "action": "search"},
        {"skill_name": "account-magazine", "action": "search", "query": None},
        {"skill_name": "account-magazine", "query": "guide"},
        {"skill_name": "account-magazine", "action": "list", "query": "guide"},
    ],
)
async def test_load_skill_query_outside_search_is_rejected_at_the_tool_boundary(arguments: dict[str, object]) -> None:
    """Fails when a search without query, or a query without search, gets past argument validation.

    Mocked eval-environment tools never run the tool body, so this boundary is the only enforcement there.
    """
    with pytest.raises(ToolValidationError) as exc_info:
        load_skill_module.load_skill.get().validate_parameters(arguments)

    assert [error["error_type"] for error in exc_info.value.details["validation_errors"]] == ["value_error"]


async def test_load_skill_rejects_padded_structured_inputs_before_catalog_lookup():
    async def _list_skills(*, db, agent_id, scope=None):
        raise AssertionError("skill catalog should not load for invalid structured inputs")

    with (
        patch.object(load_skill_module, "list_skills", side_effect=_list_skills),
        patch.object(load_skill_module, "get_database", new=AsyncMock(return_value=object())),
    ):
        with pytest.raises(ToolError, match="skill_name must be"):
            await load_skill_module.load_skill(" account-magazine ")
        with pytest.raises(ToolError, match="file_path must be"):
            await load_skill_module.load_skill("account-magazine", file_path=" references/guide.md ")
        with pytest.raises(ToolError, match="query must have no leading/trailing whitespace"):
            await load_skill_module.load_skill("account-magazine", action="search", query=" guide ")


async def test_load_skill_rejects_unknown_action_before_catalog_lookup():
    async def _list_skills(*, db, agent_id, scope=None):
        raise AssertionError("skill catalog should not load for unsupported actions")

    with (
        patch.object(load_skill_module, "list_skills", side_effect=_list_skills),
        patch.object(load_skill_module, "get_database", new=AsyncMock(return_value=object())),
        pytest.raises(ToolError, match="action must be one of"),
    ):
        await load_skill_module.load_skill("account-magazine", action="open")
