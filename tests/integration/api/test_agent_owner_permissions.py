"""Agent and tool ownership through real HTTP and PostgreSQL writes.

A signed-in member creates agents, reads their context and changes their whole configuration; tenant admins change
every agent and nobody else changes any. A member's custom tool is private to its creator until a tenant admin shares
it with the workspace; its creator changes it only while it is private, and tenant admins change every tool. Only a
tenant admin waives an approval the workspace requires.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
import os
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from agentflow_core.agent_catalog.shared_registry import set_agent_registry
from agentflow_core.app.asgi import app
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bundled.agents.research_agent import ResearchAgent
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.database.connection import close_database, get_database, set_current_tenant
from agentflow_core.guardrails.constants import PII_GUARDRAIL_ID
from agentflow_core.skills.defaults import skill_id_for
from agentflow_core.tools.tool_service import ToolService
from tests.fixtures.admin_only_agent import declare_admin_only
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.provider_model_listing import install_provider_model_listing
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tests.integration.test_agent_model_access_removal import wait_until_blocked

pytestmark = [pytest.mark.integration, pytest.mark.database]

_PREFIX = "owner_perm_"
_AGENT_DENIED = "Only the agent's creator or a tenant admin can change this agent."
_TOOL_DENIED = (
    "Only a tenant admin can change a tool shared with the workspace; its creator changes it only while it is private."
)
_MODEL = "openai/gpt-5.4-mini"


def _principal(subject: str, *, scopes: tuple[str, ...] = ()):
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id(subject),
        email=f"{subject.split('|')[-1]}@example.com",
        tenant_name=os.environ["TENANT"],
        principal_type="user",
        token_scopes=list(scopes),
    )


_ADMIN = _principal("auth0|owner-perm-admin", scopes=("agentflow:admin",))
_OWNER = _principal("auth0|owner-perm-owner")
_OTHER = _principal("auth0|owner-perm-other")


@pytest.fixture
async def owner_client(
    managed_catalog: Callable[[], None], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncClient]:
    # The shared tenant is already synced. Bootstrapping it again under this fixture's model policy would save that
    # policy's models as the tenant's guardrail defaults, for every later test on this worker.
    managed_catalog()
    set_current_tenant(os.environ["TENANT"])
    await close_database()
    set_agent_registry(DatabaseBackedRegistry(cache_enabled=False))
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={_MODEL}))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http_client:
            yield http_client
    finally:
        async with (await get_database()).async_session_factory() as session:
            prefix = {"prefix": f"{_PREFIX}%"}
            await session.execute(
                text("DELETE FROM agent_tools WHERE tool_id IN (SELECT id FROM tools WHERE name LIKE :prefix)"), prefix
            )
            await session.execute(text("DELETE FROM tools WHERE name LIKE :prefix"), prefix)
            await session.execute(text("DELETE FROM agents WHERE name LIKE :prefix"), {"prefix": "OwnerPerm%"})
            await session.commit()
        set_agent_registry(None)
        await close_database()
        set_current_tenant(None)


async def _create_agent(owner_client: AsyncClient) -> dict:
    response = await owner_client.post(
        "/api/v1/agents", json={"name": f"OwnerPerm{uuid4().hex}", "description": "Owned agent", "parent_ids": []}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _create_tool(owner_client: AsyncClient) -> dict:
    name = f"{_PREFIX}{uuid4().hex[:10]}"
    response = await owner_client.post(
        "/api/v1/tools",
        json={
            "name": name,
            "description": "Echo the input.",
            "function_code": f"export function {name}(value: string) {{ return {{ value }}; }}",
            "args_schema": {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]},
            "export_name": name,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _seed_tool(
    creator: str, *, is_public: bool, require_approval: bool = False, archived: bool = False
) -> dict[str, str]:
    """A custom tool written through the service, so a test needs no sandbox to compile one."""
    tool = await ToolService.create_tool(
        is_public=is_public,
        user_id=creator,
        name=f"{_PREFIX}{uuid4().hex[:10]}",
        description="Seeded tool",
        function_code="export function run() { return 0; }",
        auth="service",
        sandbox_mode="sugarbun",
        export_name="run",
        param_names=[],
        args_schema={"type": "object", "properties": {}, "additionalProperties": False},
        require_approval=require_approval,
    )
    if archived:
        async with (await get_database()).async_session_factory() as session:
            await session.execute(
                text("UPDATE tools SET archived_at = now() WHERE id = CAST(:id AS uuid)"), {"id": tool.id}
            )
            await session.commit()
    return {"id": tool.id, "name": tool.name}


async def _publish_prompt_blocks(owner_client: AsyncClient, agent_id: str, block_ids: list[str]) -> list[str]:
    """Publish ``block_ids`` as the agent's composition against its current revision; returns the saved ids."""
    state = (await owner_client.get(f"/api/v1/agents/{agent_id}/prompt-blocks")).json()
    published = await owner_client.put(
        f"/api/v1/agents/{agent_id}/prompt-blocks",
        json={
            "prompt_block_ids": block_ids,
            "expected_revision": state["revision"],
            "expected_catalog_revision": state["catalog_revision"],
        },
    )
    assert published.status_code == 200, published.text
    return published.json()["prompt_block_ids"]


async def test_a_member_configures_only_the_agents_they_created(act_as, owner_client: AsyncClient) -> None:
    act_as(_OWNER)
    agent = await _create_agent(owner_client)
    assert agent["editable"] is True
    agent_path = f"/api/v1/agents/{agent['id']}"
    tool = await _create_tool(owner_client)
    kb = make_knowledge_base(
        name=f"{_PREFIX}kb{uuid4().hex[:8]}", tenant=_OWNER.tenant_name, created_by_user_id=_OWNER.user_id
    )
    await kb.save_to_database()
    others_kb = make_knowledge_base(
        name=f"{_PREFIX}other{uuid4().hex[:8]}", tenant=_OTHER.tenant_name, created_by_user_id=_OTHER.user_id
    )
    await others_kb.save_to_database()
    skill_id = skill_id_for("skill-authoring")
    assignments = [f"tools/{tool['id']}", f"skills/{skill_id}", f"knowledge-bases/{kb.id}"]

    for assignment in assignments:
        assigned = await owner_client.put(f"{agent_path}/{assignment}")
        assert assigned.status_code == 200, (assignment, assigned.text)
    composition = await owner_client.get(f"{agent_path}/prompt-blocks")
    assert composition.status_code == 200, composition.text
    before = composition.json()["prompt_block_ids"]
    removable = {block["id"] for block in composition.json()["blocks"] if block["capabilities"]["can_remove"]}
    block = next(block_id for block_id in before if block_id in removable)
    without = await _publish_prompt_blocks(owner_client, agent["id"], [b for b in before if b != block])
    assert block not in without
    modelled = await owner_client.patch(agent_path, json={"llm_config": {"model": _MODEL}})
    assert modelled.status_code == 200, modelled.text
    assert modelled.json()["llm_config"]["model"] == _MODEL
    # A member assigns only what they can see: another member's private knowledge base is not found.
    hidden = await owner_client.put(f"{agent_path}/knowledge-bases/{others_kb.id}")
    assert hidden.status_code == 404, hidden.text

    act_as(_OTHER)
    seen = await owner_client.get(agent_path)
    assert seen.status_code == 200, seen.text
    assert seen.json()["editable"] is False
    refusals = [
        await owner_client.patch(agent_path, json={"description": "Not mine"}),
        await owner_client.delete(f"{agent_path}/skills/{skill_id}"),
        await owner_client.put(f"{agent_path}/tools/{tool['id']}"),
        await owner_client.delete(f"{agent_path}/knowledge-bases/{kb.id}"),
        await owner_client.get(f"{agent_path}/prompt-blocks"),
        await owner_client.delete(agent_path),
    ]
    for refused in refusals:
        assert (refused.status_code, refused.json()["message"]) == (403, _AGENT_DENIED), refused.text

    act_as(_OWNER)
    for assignment in assignments:
        removed = await owner_client.delete(f"{agent_path}/{assignment}")
        assert removed.status_code == 204, (assignment, removed.text)
    assert block in await _publish_prompt_blocks(owner_client, agent["id"], before)

    # A tenant admin changes and deletes any agent.
    act_as(_ADMIN)
    assert (await owner_client.patch(agent_path, json={"description": "Admin edit"})).status_code == 200
    assert (await owner_client.put(f"{agent_path}/skills/{skill_id}")).status_code == 200
    assert (await owner_client.delete(agent_path)).status_code == 204


async def test_an_agents_context_is_read_by_its_creator_and_tenant_admins(
    act_as, owner_client: AsyncClient, monkeypatch
) -> None:
    install_provider_model_listing(monkeypatch, {"openai": {"gpt-5.4-mini"}})
    act_as(_OWNER)
    agent = await _create_agent(owner_client)
    context_path = f"/api/v1/agents/{agent['id']}/context"
    tool = await _seed_tool(_OWNER.user_id, is_public=False)
    assert (await owner_client.put(f"/api/v1/agents/{agent['id']}/tools/{tool['id']}")).status_code == 200
    context = await owner_client.get(context_path)
    assert context.status_code == 200, context.text
    assert tool["id"] in {assigned["id"] for assigned in context.json()["tools"]}

    act_as(_OTHER)
    refused = await owner_client.get(context_path)
    assert (refused.status_code, refused.json()["message"]) == (403, _AGENT_DENIED), refused.text

    act_as(_ADMIN)
    assert (await owner_client.get(context_path)).status_code == 200


async def test_a_members_tool_is_private_until_an_admin_shares_it(act_as, owner_client: AsyncClient) -> None:
    act_as(_OWNER)
    tool = await _create_tool(owner_client)
    assert (tool["is_public"], tool["editable"]) == (False, True)
    tool_path = f"/api/v1/tools/{tool['id']}"
    own_agent = await _create_agent(owner_client)
    assigned = await owner_client.put(f"/api/v1/agents/{own_agent['id']}/tools/{tool['id']}")
    assert assigned.status_code == 200, assigned.text
    assert tool["id"] in {row["id"] for row in (await owner_client.get("/api/v1/tools")).json()}

    act_as(_OTHER)
    others_agent = await _create_agent(owner_client)
    assert tool["id"] not in {row["id"] for row in (await owner_client.get("/api/v1/tools")).json()}
    for hidden in (
        await owner_client.get(tool_path),
        await owner_client.patch(tool_path, json={"description": "Not mine"}),
        await owner_client.delete(tool_path),
        await owner_client.put(f"/api/v1/agents/{others_agent['id']}/tools/{tool['id']}"),
    ):
        assert (hidden.status_code, hidden.json()["code"]) == (404, "tool_not_found"), hidden.text
    # Creating an agent with it fails the same way as naming an unknown tool.
    named = await owner_client.post(
        "/api/v1/agents",
        json={"name": f"OwnerPerm{uuid4().hex}", "description": "No", "parent_ids": [], "tool_ids": [tool["id"]]},
    )
    assert (named.status_code, named.json()["code"]) == (404, "tool_not_found"), named.text

    act_as(_OWNER)
    sharing = await owner_client.patch(tool_path, json={"is_public": True})
    assert sharing.status_code == 403, sharing.text
    edited = await owner_client.patch(tool_path, json={"description": "Owner edit"})
    assert edited.status_code == 200, edited.text

    act_as(_ADMIN)
    shared = await owner_client.patch(tool_path, json={"is_public": True})
    assert shared.status_code == 200, shared.text
    assert shared.json()["is_public"] is True

    act_as(_OTHER)
    assert tool["id"] in {row["id"] for row in (await owner_client.get("/api/v1/tools")).json()}
    used = await owner_client.put(f"/api/v1/agents/{others_agent['id']}/tools/{tool['id']}")
    assert used.status_code == 200, used.text
    for refused in (
        await owner_client.patch(tool_path, json={"description": "Still not mine"}),
        await owner_client.delete(tool_path),
    ):
        assert (refused.status_code, refused.json()["message"]) == (403, _TOOL_DENIED), refused.text

    act_as(_ADMIN)
    assert (await owner_client.patch(tool_path, json={"description": "Admin edit"})).status_code == 200
    for agent in (own_agent, others_agent):
        assert (await owner_client.delete(f"/api/v1/agents/{agent['id']}/tools/{tool['id']}")).status_code == 204
    assert (await owner_client.delete(tool_path)).status_code == 204


async def test_a_shared_tool_changes_only_through_a_tenant_admin(act_as, owner_client: AsyncClient) -> None:
    """Fails when a creator still edits, exports or deletes their tool after an admin shares it with the workspace."""
    tool = await _seed_tool(_OWNER.user_id, is_public=False)
    tool_path = f"/api/v1/tools/{tool['id']}"
    act_as(_OWNER)
    assert (await owner_client.get(tool_path)).json()["editable"] is True
    assert (await owner_client.get(f"{tool_path}/export")).status_code == 200

    act_as(_ADMIN)
    assert (await owner_client.patch(tool_path, json={"is_public": True})).status_code == 200

    act_as(_OWNER)
    assert (await owner_client.get(tool_path)).json()["editable"] is False
    for refused in (
        await owner_client.patch(tool_path, json={"description": "Changed after sharing"}),
        await owner_client.get(f"{tool_path}/export"),
        await owner_client.delete(tool_path),
    ):
        assert (refused.status_code, refused.json()["message"]) == (403, _TOOL_DENIED), refused.text


async def test_a_member_cannot_waive_an_approval_the_workspace_requires(act_as, owner_client: AsyncClient) -> None:
    """Fails when a member's agent override turns off approval the workspace requires, on assignment or on agent
    creation, or when a member's waiver of a then-optional approval outlives an admin turning approval on."""
    required = await _seed_tool(_ADMIN.user_id, is_public=True, require_approval=True)
    optional = await _seed_tool(_ADMIN.user_id, is_public=True)
    act_as(_OWNER)
    agent = await _create_agent(owner_client)
    tools_path = f"/api/v1/agents/{agent['id']}/tools"

    waived = await owner_client.put(f"{tools_path}/{required['id']}", json={"approval_required": False})
    assert (waived.status_code, waived.json()["code"]) == (403, "tool_approval_waiver_forbidden"), waived.text
    created = await owner_client.post(
        "/api/v1/agents",
        json={
            "name": f"OwnerPerm{uuid4().hex}",
            "description": "Waives approval",
            "parent_ids": [],
            "tool_ids": [required["id"]],
            "tool_approval_overrides": {required["id"]: False},
        },
    )
    assert (created.status_code, created.json()["code"]) == (403, "tool_approval_waiver_forbidden"), created.text
    tightened = await owner_client.put(
        f"{tools_path}/{required['id']}", json={"approval_required": True, "approval_timeout": 60}
    )
    assert tightened.status_code == 200, tightened.text
    optional_waiver = await owner_client.put(f"{tools_path}/{optional['id']}", json={"approval_required": False})
    assert optional_waiver.status_code == 200, optional_waiver.text

    act_as(_ADMIN)
    turned_on = await owner_client.patch(f"/api/v1/tools/{optional['id']}", json={"approval_required": True})
    assert turned_on.status_code == 200, turned_on.text
    async with (await get_database()).async_session_factory() as session:
        config = await session.scalar(
            text("SELECT config FROM agent_tools WHERE agent_id = :agent AND tool_id = CAST(:tool AS uuid)"),
            {"agent": agent["id"], "tool": optional["id"]},
        )
    assert "require_approval" not in config
    admin_waiver = await owner_client.put(f"{tools_path}/{required['id']}", json={"approval_required": False})
    assert admin_waiver.status_code == 200, admin_waiver.text


async def test_a_tool_stays_shared_while_another_members_agent_uses_it(act_as, owner_client: AsyncClient) -> None:
    """Fails when an admin makes a tool private while another member's agent has it assigned, when the refusal leaves
    the tool private, or when anyone, an admin included, then puts the private tool on that member's agent."""
    tool = await _seed_tool(_OWNER.user_id, is_public=True)
    tool_path = f"/api/v1/tools/{tool['id']}"
    act_as(_OWNER)
    own_agent = await _create_agent(owner_client)
    assert (await owner_client.put(f"/api/v1/agents/{own_agent['id']}/tools/{tool['id']}")).status_code == 200
    act_as(_OTHER)
    others_agent = await _create_agent(owner_client)
    assigned = f"/api/v1/agents/{others_agent['id']}/tools/{tool['id']}"
    assert (await owner_client.put(assigned)).status_code == 200

    act_as(_ADMIN)
    refused = await owner_client.patch(tool_path, json={"is_public": False})
    assert (refused.status_code, refused.json()["code"]) == (409, "tool_in_use_by_other_agents"), refused.text
    assert refused.json()["details"]["agents"] == [{"id": others_agent["id"], "name": others_agent["name"]}]
    assert await _tool_is_public(tool["id"]) is True
    assert (await owner_client.delete(assigned)).status_code == 204
    assert (await owner_client.patch(tool_path, json={"is_public": False})).status_code == 200
    stranded = await owner_client.put(assigned)
    assert (stranded.status_code, stranded.json()["code"]) == (409, "tool_private_to_creator"), stranded.text

    act_as(_OTHER)
    assert (await owner_client.get(tool_path)).status_code == 404


async def _tool_is_public(tool_id: str) -> bool:
    async with (await get_database()).async_session_factory() as session:
        return await session.scalar(text("SELECT is_public FROM tools WHERE id = CAST(:id AS uuid)"), {"id": tool_id})


async def test_a_private_tool_goes_only_on_agents_its_creator_created(act_as, owner_client: AsyncClient) -> None:
    """Fails when anyone, a tenant admin included, assigns a member's private tool to an agent that member did not
    create, by assignment or by creating an agent with it, before it is shared with the workspace."""
    tool = await _seed_tool(_OWNER.user_id, is_public=False)
    act_as(_OWNER)
    own_agent = await _create_agent(owner_client)
    assert (await owner_client.put(f"/api/v1/agents/{own_agent['id']}/tools/{tool['id']}")).status_code == 200

    act_as(_ADMIN)
    admins_agent = await _create_agent(owner_client)
    assigned = f"/api/v1/agents/{admins_agent['id']}/tools/{tool['id']}"
    refusals = [
        await owner_client.put(assigned),
        await owner_client.post(
            "/api/v1/agents",
            json={
                "name": f"OwnerPerm{uuid4().hex}",
                "description": "Takes a private tool",
                "parent_ids": [],
                "tool_ids": [tool["id"]],
            },
        ),
    ]
    for refused in refusals:
        assert (refused.status_code, refused.json()["code"]) == (409, "tool_private_to_creator"), refused.text
        assert refused.json()["details"] == {"tool_ids": [tool["id"]]}
    async with (await get_database()).async_session_factory() as session:
        holders = (
            await session.scalars(
                text("SELECT agent_id FROM agent_tools WHERE tool_id = CAST(:id AS uuid) AND archived_at IS NULL"),
                {"id": tool["id"]},
            )
        ).all()
    assert holders == [own_agent["id"]]

    assert (await owner_client.patch(f"/api/v1/tools/{tool['id']}", json={"is_public": True})).status_code == 200
    assert (await owner_client.put(assigned)).status_code == 200


async def test_a_skill_never_carries_a_private_tool_to_another_members_agent(act_as, owner_client: AsyncClient) -> None:
    """Fails when a skill's required tools grant a member's private tool to an agent that member did not create,
    whether the skill is created on the agent, assigned to it, or edited to require the tool."""
    tool = await _seed_tool(_OWNER.user_id, is_public=False)
    act_as(_ADMIN)
    agent = await _create_agent(owner_client)
    skill_ids: list[str] = []

    async def create_skill(required_tools: list[str], agent_ids: list[str]):
        name = f"owner-perm-{uuid4().hex[:10]}"
        preview = await owner_client.post(
            "/api/v1/skills/preview", json={"files": {f"{name}/SKILL.md": "---\ndescription: Uses a tool.\n---\nGo.\n"}}
        )
        assert preview.status_code == 200, preview.text
        response = await owner_client.post(
            "/api/v1/skills", json={**preview.json(), "required_tools": required_tools, "agent_ids": agent_ids}
        )
        if response.status_code == 201:
            skill_ids.append(response.json()["id"])
        return response

    try:
        refusals = [await create_skill([tool["name"]], [agent["id"]])]
        unassigned = await create_skill([tool["name"]], [])
        assert unassigned.status_code == 201, unassigned.text
        refusals.append(await owner_client.put(f"/api/v1/agents/{agent['id']}/skills/{unassigned.json()['id']}"))
        plain = await create_skill([], [agent["id"]])
        assert plain.status_code == 201, plain.text
        refusals.append(
            await owner_client.patch(f"/api/v1/skills/{plain.json()['id']}", json={"required_tools": [tool["name"]]})
        )
        for refused in refusals:
            assert (refused.status_code, refused.json()["code"]) == (409, "tool_private_to_creator"), refused.text
            assert refused.json()["details"] == {"tool_ids": [tool["id"]]}
        async with (await get_database()).async_session_factory() as session:
            holders = await session.scalar(
                text("SELECT count(*) FROM agent_tools WHERE tool_id = CAST(:id AS uuid) AND archived_at IS NULL"),
                {"id": tool["id"]},
            )
        assert holders == 0
    finally:
        database = await get_database()
        for skill_id in skill_ids:
            await ContentCatalogStore(database).delete_db_skill(skill_id)


async def test_only_an_admin_lets_a_tool_run_without_approval(act_as, owner_client: AsyncClient) -> None:
    """Fails when a member turns off approval on their own tool."""
    tool = await _seed_tool(_OWNER.user_id, is_public=False, require_approval=True)
    act_as(_OWNER)
    waived = await owner_client.patch(f"/api/v1/tools/{tool['id']}", json={"approval_required": False})
    assert (waived.status_code, waived.json()["code"]) == (403, "tool_approval_waiver_forbidden"), waived.text
    act_as(_ADMIN)
    assert (
        await owner_client.patch(f"/api/v1/tools/{tool['id']}", json={"approval_required": False})
    ).status_code == 200


async def test_a_member_creates_tools_that_need_approval_and_no_integrations(act_as, owner_client: AsyncClient) -> None:
    """Fails when a member creates a tool that runs without approval or with workspace integration credentials,
    declares integrations on their own tool, or changes the code an admin's integrations run; the member's other
    edits keep those integrations."""
    act_as(_OWNER)
    name = f"{_PREFIX}{uuid4().hex[:10]}"
    body = {
        "name": name,
        "description": "Echo the input.",
        "function_code": f"export function {name}(value: string) {{ return {{ value }}; }}",
        "args_schema": {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]},
        "export_name": name,
    }
    integrations = [{"integration_id": "perplexity", "mode": "required"}]
    waived = await owner_client.post("/api/v1/tools", json={**body, "approval_required": False})
    assert (waived.status_code, waived.json()["code"]) == (403, "tool_approval_waiver_forbidden"), waived.text
    with_credentials = await owner_client.post("/api/v1/tools", json={**body, "integration_dependencies": integrations})
    assert (with_credentials.status_code, with_credentials.json()["code"]) == (
        403,
        "tool_integrations_forbidden",
    ), with_credentials.text
    created = await owner_client.post("/api/v1/tools", json=body)
    assert created.status_code == 201, created.text
    assert created.json()["approval_required"] is True
    tool_path = f"/api/v1/tools/{created.json()['id']}"
    declared = await owner_client.patch(tool_path, json={"integration_dependencies": integrations})
    assert (declared.status_code, declared.json()["code"]) == (403, "tool_integrations_forbidden"), declared.text

    act_as(_ADMIN)
    granted = await owner_client.patch(tool_path, json={"integration_dependencies": integrations})
    assert granted.status_code == 200, granted.text
    act_as(_OWNER)
    edited = await owner_client.patch(tool_path, json={"description": "Still uses the admin's integration."})
    assert edited.status_code == 200, edited.text
    removed = await owner_client.patch(tool_path, json={"integration_dependencies": []})
    assert (removed.status_code, removed.json()["code"]) == (403, "tool_integrations_forbidden"), removed.text
    recoded = {"function_code": f"export function {name}(value: string) {{ return {{ value, again: value }}; }}"}
    rewritten = await owner_client.patch(tool_path, json=recoded)
    assert (rewritten.status_code, rewritten.json()["code"]) == (403, "tool_integrations_forbidden"), rewritten.text
    act_as(_ADMIN)
    assert (await owner_client.patch(tool_path, json=recoded)).status_code == 200


async def test_a_member_restores_a_version_only_without_workspace_integrations(
    act_as, owner_client: AsyncClient
) -> None:
    """Fails when a member restores a version of their tool whose integrations differ from the current ones, or any
    version while the tool has integrations; a member restores versions of a tool without any."""
    act_as(_OWNER)
    name = f"{_PREFIX}{uuid4().hex[:10]}"
    created = await owner_client.post(
        "/api/v1/tools",
        json={
            "name": name,
            "description": "Echo the input.",
            "function_code": f"export function {name}(value: string) {{ return {{ value }}; }}",
            "args_schema": {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]},
            "export_name": name,
        },
    )
    assert created.status_code == 201, created.text
    tool_path = f"/api/v1/tools/{created.json()['id']}"
    integrations = [{"integration_id": "perplexity", "mode": "required"}]

    async def revise(body: dict) -> int:
        response = await owner_client.patch(tool_path, json=body)
        assert response.status_code == 200, response.text
        return response.json()["revision"]

    async def restore(revision: int, expected_revision: int):
        return await owner_client.post(
            f"{tool_path}/versions/{revision}/restore", json={"expected_revision": expected_revision}
        )

    act_as(_ADMIN)
    granted = await revise({"integration_dependencies": integrations})
    current = await revise({"integration_dependencies": []})
    act_as(_OWNER)
    with_integrations = await restore(granted, current)
    assert (with_integrations.status_code, with_integrations.json()["code"]) == (
        403,
        "tool_integrations_forbidden",
    ), with_integrations.text
    restored = await restore(1, current)
    assert restored.status_code == 200, restored.text

    act_as(_ADMIN)
    current = await revise({"integration_dependencies": integrations})
    act_as(_OWNER)
    while_integrated = await restore(granted, current)
    assert (while_integrated.status_code, while_integrated.json()["code"]) == (
        403,
        "tool_integrations_forbidden",
    ), while_integrated.text
    act_as(_ADMIN)
    assert (await restore(1, current)).status_code == 200


async def test_a_member_changes_guardrails_only_on_their_own_agents(act_as, owner_client: AsyncClient) -> None:
    """Fails when a member cannot add and remove a guardrail on an agent they created, or can on another member's."""
    act_as(_OTHER)
    others_agent = await _create_agent(owner_client)
    act_as(_OWNER)
    own_agent = await _create_agent(owner_client)
    own = f"/api/v1/agents/{own_agent['id']}/guardrails/{PII_GUARDRAIL_ID}"
    assert (await owner_client.put(own)).status_code == 200
    assert (await owner_client.delete(own)).status_code == 204
    others = f"/api/v1/agents/{others_agent['id']}/guardrails/{PII_GUARDRAIL_ID}"
    for refused in (await owner_client.put(others), await owner_client.delete(others)):
        assert (refused.status_code, refused.json()["code"]) == (403, "agent_configuration_forbidden"), refused.text


async def test_a_member_cannot_reuse_the_name_of_another_members_deleted_tool(
    act_as, owner_client: AsyncClient
) -> None:
    """Fails when creating a tool takes over an archived tool that another member created."""
    archived = await _seed_tool(_OTHER.user_id, is_public=False, archived=True)
    act_as(_OWNER)
    response = await owner_client.post(
        "/api/v1/tools",
        json={
            "name": archived["name"],
            "description": "Takes the name",
            "function_code": f"export function {archived['name']}(value: string) {{ return {{ value }}; }}",
            "args_schema": {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]},
            "export_name": archived["name"],
        },
    )
    assert (response.status_code, response.json()["code"]) == (409, "tool_name_taken"), response.text
    async with (await get_database()).async_session_factory() as session:
        creator = await session.scalar(
            text("SELECT created_by_user_id FROM tools WHERE id = CAST(:id AS uuid)"), {"id": archived["id"]}
        )
    assert creator == _OTHER.user_id


async def test_attaching_a_sub_agent_requires_changing_the_parent(act_as, owner_client: AsyncClient) -> None:
    """Fails when a member attaches or detaches a sub-agent on a parent agent they did not create."""
    act_as(_OTHER)
    others_agent = await _create_agent(owner_client)
    act_as(_OWNER)
    own_agent = await _create_agent(owner_client)
    refusals = [
        await owner_client.put(f"/api/v1/agents/{others_agent['id']}/sub-agents/{own_agent['id']}"),
        await owner_client.post(
            "/api/v1/agents",
            json={"name": f"OwnerPerm{uuid4().hex}", "description": "Child", "parent_ids": [others_agent["id"]]},
        ),
    ]
    # Attaching another member's agent under the caller's own agent changes only the caller's agent.
    attached = await owner_client.put(f"/api/v1/agents/{own_agent['id']}/sub-agents/{others_agent['id']}")
    assert attached.status_code == 200, attached.text
    path = f"/api/v1/agents/{own_agent['id']}/sub-agents/{others_agent['id']}"
    for body, expected in [
        ({"approval_required": True, "approval_timeout": 90}, {"require_approval": True, "approval_timeout": 90}),
        (None, {"require_approval": True, "approval_timeout": 90}),
        ({"approval_required": False}, {"require_approval": False}),
        ({}, {}),
    ]:
        changed = await owner_client.put(path, json=body)
        assert changed.status_code == 200, changed.text
        async with (await get_database()).async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT config FROM agent_subagents WHERE parent_id=:p AND child_id=:c"),
                    {"p": own_agent["id"], "c": others_agent["id"]},
                )
                == expected
            )
    act_as(_OTHER)
    refusals.append(await owner_client.delete(f"/api/v1/agents/{own_agent['id']}/sub-agents/{others_agent['id']}"))
    for refused in refusals:
        assert (refused.status_code, refused.json()["code"]) == (403, "agent_configuration_forbidden"), refused.text


async def test_an_assignment_racing_an_unshare_never_leaves_a_private_tool_on_another_members_agent(
    act_as, owner_client: AsyncClient
) -> None:
    """Fails when an assignment that starts while an admin is making the tool private reads the tool as still shared
    and commits after the un-share."""
    tool = await _seed_tool(_OWNER.user_id, is_public=True)
    act_as(_OTHER)
    others_agent = await _create_agent(owner_client)
    async with (await get_database()).async_session_factory() as unsharing:
        assert await ToolService.set_tool_public(tool["id"], False, session=unsharing) is not None
        unsharing_pid = await unsharing.scalar(text("SELECT pg_backend_pid()"))
        assignment = asyncio.create_task(owner_client.put(f"/api/v1/agents/{others_agent['id']}/tools/{tool['id']}"))
        await wait_until_blocked((await get_database()).async_session_factory, unsharing_pid, assignment)
        await unsharing.commit()
    assigned = await assignment
    assert (assigned.status_code, assigned.json()["code"]) == (404, "tool_not_found"), assigned.text
    async with (await get_database()).async_session_factory() as session:
        held = await session.scalar(
            text(
                "SELECT count(*) FROM agent_tools WHERE agent_id = :agent AND tool_id = CAST(:tool AS uuid) "
                "AND archived_at IS NULL"
            ),
            {"agent": others_agent["id"], "tool": tool["id"]},
        )
    assert held == 0


async def test_a_members_own_top_level_agent_is_an_evaluation_candidate(
    act_as, owner_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if the agent a member created without a parent is not an evaluation candidate for them or for another
    member who can see it, or if a member is offered an agent they cannot see."""
    declare_admin_only(monkeypatch, ResearchAgent)
    restricted = await AgentDefinitionStore(await get_database()).get_agent_by_name(ResearchAgent.__name__)
    assert restricted is not None
    act_as(_OWNER)
    agent = await _create_agent(owner_client)

    offered = {}
    for principal in (_OWNER, _OTHER, _ADMIN):
        act_as(principal)
        response = await owner_client.get("/api/v1/agent-lab/candidates")
        assert response.status_code == 200, response.text
        offered[principal.user_id] = {candidate["agent_id"]: candidate for candidate in response.json()["candidates"]}

    for member in (_OWNER, _OTHER):
        assert offered[member.user_id][agent["id"]]["kind"] == "agent"
        assert offered[member.user_id][agent["id"]]["is_available"] is True
        assert restricted.id not in offered[member.user_id]
    assert {agent["id"], restricted.id} <= set(offered[_ADMIN.user_id])
