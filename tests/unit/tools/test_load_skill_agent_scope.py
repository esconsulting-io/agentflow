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

from framework.context.tool_context import clear_context, set_skills, set_tools
from framework.exceptions import ToolError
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
    request = SimpleNamespace(knowledge_bases=None, skills=None, artifacts=None)
    apply_runtime_effective_resources_to_request(request, principal)
    if request.skills is not None:
        set_skills(request.skills)

    # Keep the real list_skills intersection and runtime decision checks; only
    # the database boundary and content hydration are stubbed.
    session = AsyncMock()
    session.execute.return_value = MagicMock(all=lambda: [(bound.id, bound.name, bound.description, "", [])])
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
    assert session.execute.call_args.args[1] == {"agent_id": "agent-main"}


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
        pytest.raises(ToolError, match="needs tools newly_required_tool") as exc_info,
    ):
        await load_skill_module.load_skill("changing-skill")
    assert exc_info.value.error_type == "SKILL_REQUIREMENTS_UNAVAILABLE"


async def test_load_skill_omitted_run_scope_filters_denied_bound_skill(monkeypatch):
    bound = _skill(id="skill-denied", name="account-magazine")
    monkeypatch.setattr(load_skill_module, "list_skills", AsyncMock(return_value=[bound]))
    monkeypatch.setattr(load_skill_module, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(load_skill_module, "runtime_resource_is_enabled", lambda *_args, **_kwargs: False)

    with pytest.raises(ToolError, match="not found in this agent's catalog"):
        await load_skill_module.load_skill("account-magazine")
