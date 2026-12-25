from __future__ import annotations

from unittest.mock import ANY, AsyncMock, patch
from xml.etree import ElementTree

import pytest

from agentflow_core.context.tool_context import clear_context, set_runtime_resources, set_tools
from agentflow_core.extensions import register_resource_policy
from agentflow_core.extensions.contributions import extension_contribution_registry
from agentflow_core.observability.usage_context import set_agent_id
from agentflow_core.prompts import catalog_block
from agentflow_core.prompts.builtins.dynamic.available_skills import PROMPT as available_skills_prompt
from agentflow_core.prompts.errors import PromptBlockEmpty, SkipPromptBlockCache
from agentflow_core.resource_catalog import RuntimeResourceCatalog
from agentflow_core.skills import Skill
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.fixtures.skills import build_skill


@pytest.fixture(autouse=True)
def _bind_skills_prompt_context():
    clear_context()
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="t1",
        user_id=canonical_test_user_id("u1"),
        agent_id="agent-main",
    )
    yield
    clear_context()


def test_load_skill_gate_reads_bound_tool_contextvar() -> None:
    assert available_skills_prompt._load_skill_scope_key() == "load_skill:unavailable"  # unbound catalog
    set_tools(["load_skill"])
    assert available_skills_prompt._load_skill_scope_key() == "load_skill:available"
    set_tools(["retrieval"])
    assert available_skills_prompt._load_skill_scope_key() == "load_skill:unavailable"
    set_tools([])
    assert available_skills_prompt._load_skill_scope_key() == "load_skill:unavailable"


async def test_renders_catalog_when_load_skill_bound() -> None:
    set_tools(["load_skill"])

    async def _list_skills(*, db, agent_id, scope, goal_mode_active=False, tool_names=None):  # noqa: ARG001
        return [build_skill(id="s1", name="brand", description="Brand guidance.", body="Brand body.")]

    with (
        patch.object(available_skills_prompt, "list_runtime_skills", side_effect=_list_skills),
        patch.object(catalog_block, "get_database", return_value=object()),
    ):
        rendered = await available_skills_prompt.render()

    catalog = ElementTree.fromstring(rendered)
    assert catalog.tag == "available_skills"
    assert catalog.findtext("skill/name") == "brand"
    assert catalog.findtext("skill/description") == "Brand guidance."
    assert catalog.find(".//id") is None
    assert "s1" not in rendered


async def test_runtime_policy_denial_never_enters_skill_prompt_or_shared_cache_key() -> None:
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("u1"),
        tenant_name="t1",
        runtime_provider="external",
        runtime_scope_path=({"provider": "external", "scopeType": "account", "scopeId": "account-1"},),
        runtime_context={
            "effectiveConfigDetail": {
                "resourceDecisions": [
                    {
                        "version": "v1",
                        "registered": True,
                        "strategy": "catalog",
                        "resourceType": "skill",
                        "resourceId": "s-denied",
                        "bindingAction": "remove",
                        "enabled": False,
                        "scopeType": "hq_account",
                        "scopeId": "hq-1",
                    }
                ]
            }
        },
        token_claims={"policy_snapshot_digest": "digest-account-1"},
    )
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="t1",
        user_id=principal.user_id,
        agent_id="agent-main",
        auth_principal=principal,
    )

    set_tools(["load_skill"])
    # The run's bound composition; list_runtime_skills applies the principal's policy to it.
    set_runtime_resources(
        RuntimeResourceCatalog(
            skills=[
                build_skill(id="s-denied", name="denied", description="Must stay hidden.", body=""),
                build_skill(id="s-allowed", name="allowed", description="May render.", body=""),
            ],
            artifacts=[],
        )
    )

    with patch.object(catalog_block, "get_database", return_value=object()):
        account_key = available_skills_prompt._skills_scope_key()
        rendered = await available_skills_prompt.render()

    assert "denied" not in rendered
    assert "allowed" in rendered

    rotated = principal.model_copy(update={"token_claims": {"policy_snapshot_digest": "digest-account-2"}})
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="t1",
        user_id=rotated.user_id,
        agent_id="agent-main",
        auth_principal=rotated,
    )
    assert available_skills_prompt._skills_scope_key() != account_key


@pytest.mark.parametrize("admin_only", [False, True])
async def test_extension_authoring_policy_separates_admin_and_runtime_catalogs(admin_only: bool) -> None:
    from agentflow_core.context.tool_context import set_auth_principal

    set_tools(["load_skill"])
    admin = authenticated_principal_fixture(
        user_id="auth0|admin", tenant_name="t1", token_scopes=("agentflow:admin",), token_use="user_exchange"
    )

    set_runtime_resources(
        RuntimeResourceCatalog(
            skills=[
                build_skill(id="s-author", name="skill-authoring", description="Create a skill.", body=""),
                build_skill(id="s-brand", name="brand", description="Brand guidance.", body=""),
            ],
            artifacts=[],
        )
    )

    baseline = extension_contribution_registry.snapshot()
    try:
        register_resource_policy("skill", "skill-authoring", default_agents=("MainAgent",), admin_only=admin_only)
        with patch.object(catalog_block, "get_database", return_value=object()):
            set_auth_principal(admin)
            admin_key = available_skills_prompt._skills_scope_key()
            admin_catalog = ElementTree.fromstring(await available_skills_prompt.render())
            assert [skill.findtext("name") for skill in admin_catalog.findall("skill")] == ["skill-authoring", "brand"]

            set_auth_principal(admin.model_copy(update={"token_use": "runtime_session"}))
            assert available_skills_prompt._skills_scope_key() != admin_key
            runtime_catalog = ElementTree.fromstring(await available_skills_prompt.render())
            expected_names = ["brand"] if admin_only else ["skill-authoring", "brand"]
            assert [skill.findtext("name") for skill in runtime_catalog.findall("skill")] == expected_names
    finally:
        extension_contribution_registry.restore(baseline)


async def test_omits_block_when_load_skill_not_bound() -> None:
    set_tools([])
    list_skills = AsyncMock(side_effect=AssertionError("disabled skills must not query the catalog"))

    with patch.object(available_skills_prompt, "list_runtime_skills", list_skills), pytest.raises(PromptBlockEmpty):
        await available_skills_prompt.render()

    list_skills.assert_not_awaited()


async def test_listing_failure_raises_skip_instead_of_caching_empty() -> None:
    set_tools(["load_skill"])
    listing_error = RuntimeError("skills catalog unavailable")

    with (
        patch.object(available_skills_prompt, "list_runtime_skills", side_effect=listing_error),
        patch.object(catalog_block, "get_database", return_value=object()),
        pytest.raises(SkipPromptBlockCache) as excinfo,
    ):
        await available_skills_prompt.render()

    assert excinfo.value.__cause__ is listing_error


async def test_available_skills_hides_skill_when_required_tool_is_deselected(monkeypatch: pytest.MonkeyPatch):
    podcast = build_skill(
        id="podcast",
        name="podcast-production",
        description="Podcast guidance",
        body="",
        required_tools=frozenset({"create_podcast_episode"}),
    )
    general = build_skill(id="general", name="general", description="General guidance", body="")
    list_skills = AsyncMock(return_value=[general, podcast])
    captured: dict[str, list[Skill]] = {}

    async def _render_catalog_block(*, list_func, **_kwargs):
        captured["skills"] = await list_func(db=object(), agent_id="agent-main", scope=None)
        return "<available_skills />"

    monkeypatch.setattr(available_skills_prompt, "list_runtime_skills", list_skills)
    monkeypatch.setattr(available_skills_prompt, "render_catalog_block", _render_catalog_block)
    set_tools({"load_skill"})

    await available_skills_prompt.render()

    assert [skill.name for skill in captured["skills"]] == ["general"]
    list_skills.assert_awaited_once_with(
        db=ANY, agent_id="agent-main", scope=None, goal_mode_active=False, tool_names=frozenset({"load_skill"})
    )


async def test_available_skills_keeps_skill_when_required_tool_is_selected(monkeypatch: pytest.MonkeyPatch):
    podcast = build_skill(
        id="podcast",
        name="podcast-production",
        description="Podcast guidance",
        body="",
        required_tools=frozenset({"create_podcast_episode"}),
    )
    captured: dict[str, list[Skill]] = {}

    async def _render_catalog_block(*, list_func, **_kwargs):
        captured["skills"] = await list_func(db=object(), agent_id="agent-main", scope=None)
        return "<available_skills />"

    monkeypatch.setattr(available_skills_prompt, "list_runtime_skills", AsyncMock(return_value=[podcast]))
    monkeypatch.setattr(available_skills_prompt, "render_catalog_block", _render_catalog_block)
    set_tools({"load_skill", "create_podcast_episode"})

    await available_skills_prompt.render()

    assert [skill.name for skill in captured["skills"]] == ["podcast-production"]


def test_scope_key_separates_tool_availability_states() -> None:
    set_agent_id("agent-x")
    set_tools(["load_skill", "create_podcast_episode"])
    enabled_key = available_skills_prompt._skills_scope_key()
    set_tools(["load_skill"])
    filtered_key = available_skills_prompt._skills_scope_key()
    set_tools([])
    disabled_key = available_skills_prompt._skills_scope_key()

    assert enabled_key != filtered_key
    assert "|load_skill:available|" in filtered_key
    assert filtered_key.endswith("|goal=False|bound=unbound")
    assert "|load_skill:unavailable|" in disabled_key
    assert disabled_key.endswith("|goal=False|bound=unbound")
    assert enabled_key != disabled_key


def test_scope_key_isolates_goal_catalog_from_ordinary_turns() -> None:
    from agentflow_core.context.tool_context import bind_resource_scopes_from_request_context
    from agentflow_core.execution.runtime_context import RuntimeContext

    set_tools(["load_skill"])
    bind_resource_scopes_from_request_context(RuntimeContext(memory_enabled=True))
    ordinary = available_skills_prompt._skills_scope_key()
    bind_resource_scopes_from_request_context(RuntimeContext(memory_enabled=True, goal_mode_active=True))
    assert available_skills_prompt._skills_scope_key() != ordinary
    bind_resource_scopes_from_request_context(RuntimeContext(memory_enabled=True))
    assert available_skills_prompt._skills_scope_key() == ordinary
