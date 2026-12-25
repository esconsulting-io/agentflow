"""A customer tool's integration requirements belong to the tenant database that stores the tool.

Tool names are unique per tenant database only, so two tenants can each own a customer tool of the same name with
different integration requirements. Driven through the production persistence, assigned-tool resolution,
availability filter and manifest builder against two migrated tenant databases.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import os
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.agents.agent import Agent
from agentflow_core.app.endpoints import manifests
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.integrations.availability import filter_required_integration_tools
from agentflow_core.tools.assigned_catalog import resolve_assigned_tools
from agentflow_core.tools.tool import Tool
from agentflow_core.tools.tool_service import ToolService
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]

_OWNER = canonical_test_user_id("tool-dependency-tenancy")
_FUNCTION_CODE = "export async function run(args) {\n  return { ok: true };\n}\n"
_REQUIRES_PERPLEXITY = [{"integration_id": "perplexity", "mode": "required"}]
_OPTIONALLY_USES_NEWSAPI = [{"integration_id": "newsapi", "mode": "optional"}]


@pytest.fixture
async def shared_tool_name(owned_tenant: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """One tool name stored in two tenant databases: Perplexity required in one, NewsAPI optional in the other."""
    monkeypatch.delenv("PERPLEXITY_API_KEY", raising=False)
    name = f"tenancy_probe_{uuid.uuid4().hex[:12]}"
    other_tenant = os.environ["TENANT"]
    for tenant, dependencies in ((owned_tenant, _REQUIRES_PERPLEXITY), (other_tenant, _OPTIONALLY_USES_NEWSAPI)):
        async with tenant_context(tenant):
            await ToolService.create_tool(
                is_public=True,
                user_id=_OWNER,
                name=name,
                description="Tenancy probe.",
                function_code=_FUNCTION_CODE,
                integration_dependencies=dependencies,
                export_name="run",
                param_names=[],
            )
    try:
        yield name
    finally:
        async with tenant_context(other_tenant):
            db = await get_database()
            async with db.async_session_factory() as session:
                await session.execute(sa.text("DELETE FROM tools WHERE name = :name"), {"name": name})
                await session.commit()


async def _load(tenant: str, name: str) -> tuple[Tool, list[str]]:
    """Load the tenant's stored tool and report which assigned tools its integrations leave available."""
    async with tenant_context(tenant):
        [tool], available = await resolve_assigned_tools("TenancyProbeAgent", [name])
    return tool, [entry.name for entry in available]


async def _available(tenant: str, tool: Tool) -> list[str]:
    async with tenant_context(tenant):
        return [entry.name for entry in await filter_required_integration_tools([tool], tenant_id=tenant)]


def _manifest_dependencies(tool: Tool) -> list[dict]:
    agent = Agent(
        name=f"TenancyProbeAgent{uuid.uuid4().hex[:8]}",
        description="Tool dependency tenancy agent",
        llm_config={"model": "openai/gpt-5.4-mini"},
    )
    agent.tool_manager.register_tool(tool)
    [entry] = [entry for entry in manifests.tools(agent) if entry["name"] == tool.name]
    return entry["integration_dependencies"]


async def test_same_named_customer_tools_keep_their_own_tenants_integration_requirements(
    owned_tenant: str, shared_tool_name: str
) -> None:
    other_tenant = os.environ["TENANT"]

    gated_tool, gated_available = await _load(owned_tenant, shared_tool_name)
    assert gated_available == []
    open_tool, open_available = await _load(other_tenant, shared_tool_name)
    assert open_available == [shared_tool_name]

    # The other tenant's load came last: the first tenant's tool still requires the unconfigured integration.
    assert await _available(owned_tenant, gated_tool) == []
    assert _manifest_dependencies(gated_tool) == _REQUIRES_PERPLEXITY

    # The gated tenant's load comes last: the other tenant's tool stays available with its own optional dependency.
    _, gated_available = await _load(owned_tenant, shared_tool_name)
    assert gated_available == []
    assert await _available(other_tenant, open_tool) == [shared_tool_name]
    assert _manifest_dependencies(open_tool) == _OPTIONALLY_USES_NEWSAPI
