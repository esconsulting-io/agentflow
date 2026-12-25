"""Saved tool mocks are checked against the tool's output contract without calling the tool."""

import os
from uuid import UUID, uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
import pytest

from agentflow_core.app.endpoints import evals
from agentflow_core.database.connection import get_async_session
from agentflow_core.database.migration_models import ToolModel
from agentflow_core.evals.tool_behavior import tool_contract_hash
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.tool import Tool
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


class TicketCount(BaseModel):
    count: int


async def test_invalid_mock_cannot_be_saved(requires_database):
    async def read_tickets() -> TicketCount:
        raise AssertionError("Saving a question set must never run a real tool")

    tool = Tool(name=f"read_tickets_{uuid4().hex}", description="Tickets", func=read_tickets)
    tool_registry.register_tool(tool)
    principal = authenticated_principal_fixture(user_id=f"template-{uuid4().hex}", tenant_name=os.environ["TENANT"])
    async with get_async_session() as session:
        session.add(ToolModel(is_public=True, id=UUID(str(tool.id)), name=tool.name, source="system"))
        await session.commit()
    app = FastAPI()
    app.include_router(evals.router, prefix="/api/v1")
    app.dependency_overrides[evals.get_current_principal] = lambda: principal
    mock = {
        "tool_id": str(tool.id),
        "tool_name": tool.name,
        "contract_hash": tool_contract_hash(tool),
        "response": {"count": 7},
    }
    question = {"turns": [{"question": "How many?", "expected_answer": "7"}], "tool_mocks": [mock]}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post("/api/v1/evals/question-sets", json={"name": "Tickets", "questions": [question]})
        assert created.status_code == 201, created.text
        assert created.json()["questions"][0]["tool_mocks"] == [mock]
        bad = {**question, "tool_mocks": [{**mock, "response": {"count": "not-a-number"}}]}
        rejected = await client.put(
            f"/api/v1/evals/question-sets/{created.json()['id']}", json={"name": "Tickets", "questions": [bad]}
        )
        assert rejected.status_code == 422, rejected.text
        unchanged = await client.get(f"/api/v1/evals/question-sets/{created.json()['id']}")
        assert unchanged.json()["questions"][0]["tool_mocks"] == [mock]
