"""An Agent Lab seed carries the source response with its citations already canonical.

The seed response is copied into a new lab conversation, where the source conversation's handles name nothing.
Runs the real seed route against a bootstrapped tenant with a citation allocated by the production allocator.
"""

from collections.abc import AsyncIterator
from datetime import datetime, timedelta
import uuid

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio

from agentflow_core.app.endpoints import agent_lab
from agentflow_core.app.endpoints.principal_guards import MACHINE_TENANT_ADMIN_SCOPE
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.citations.assignment import assign_web_search_citations
from agentflow_core.citations.authority import CitationAuthority
from agentflow_core.citations.handles import build_web_citation, render_cite_tag
from agentflow_core.citations.keys import CITATION_AUTHORITY_METADATA_KEY
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import AGENT_TEXT_PART_TYPE, ConversationPartData
from agentflow_core.database.connection import get_database
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_agent_lab_seed_fidelity import record_final_request

pytestmark = [pytest.mark.integration, pytest.mark.database]

_STARTED_AT = datetime(2026, 11, 28, 9, 0)


@pytest_asyncio.fixture
async def agent_lab_client(bootstrapped_tenant: str) -> AsyncIterator[tuple[httpx.AsyncClient, str]]:
    await bootstrap_tenant(await get_database())
    user_id = f"lab-seed-{uuid.uuid4().hex[:8]}"
    principal = authenticated_principal_fixture(
        user_id=user_id, tenant_name=bootstrapped_tenant, token_scopes=(MACHINE_TENANT_ADMIN_SCOPE,)
    )
    app = FastAPI()
    app.include_router(agent_lab.router, prefix="/api/v1")
    app.dependency_overrides[agent_lab.get_current_principal] = lambda: principal
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver/api/v1") as client:
        yield client, principal.user_id


async def test_seed_response_expands_source_citations_to_canonical_tags(agent_lab_client) -> None:
    client, user_id = agent_lab_client
    agent = await AgentDefinitionStore(await get_database()).get_agent_by_name("MainAgent")
    assert agent is not None
    conversation = await ConversationService.create_conversation(
        owner_user_id=user_id, agent_id=agent.id, title="Quarterly revenue"
    )
    source = {"type": "web", "url": "https://reports.test/q3", "title": "Q3 report"}
    search_result = {"type": "search_web_result", "sources": [{"citation": source}]}
    await assign_web_search_citations(search_result, conversation_id=conversation.id)
    handle = search_result["sources"][0]["cite"]
    root_call_id = f"call_root_{uuid.uuid4().hex[:12]}"
    authority = CitationAuthority(conversation.id, root_call_id, (int(handle[1:]),), (f"call_search_{handle}",))
    user_part_id, assistant_part_id = f"part_{uuid.uuid4().hex[:16]}", f"part_{uuid.uuid4().hex[:16]}"
    await insert_historical_conversation_parts(
        ConversationPartData(
            id=user_part_id,
            conversation_id=conversation.id,
            part_type="user",
            seq=1,
            content="How did revenue do?",
            started_at=_STARTED_AT,
        ),
        ConversationPartData(
            id=assistant_part_id,
            conversation_id=conversation.id,
            part_type=AGENT_TEXT_PART_TYPE,
            seq=2,
            call_id=root_call_id,
            status="completed",
            content=f'Revenue rose 12%<cite ref="{handle}"/>.',
            extra_metadata={CITATION_AUTHORITY_METADATA_KEY: authority.to_metadata()},
            started_at=_STARTED_AT + timedelta(seconds=5),
        ),
    )

    await record_final_request(
        conversation.id, root_call_id, agent, model=(agent.llm_config or {}).get("model", "openai/gpt-5.4")
    )

    response = await client.get(
        "/agent-lab/seed",
        params={
            "source_conversation_id": conversation.id,
            "source_assistant_part_id": assistant_part_id,
            "source_user_part_id": user_part_id,
            "source_agent_id": agent.id,
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["response"] == f"Revenue rose 12%{render_cite_tag(build_web_citation(source))}."
