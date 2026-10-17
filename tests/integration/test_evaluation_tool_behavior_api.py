"""Stored examples respect identity, revision and ownership without calling the tool."""

from datetime import datetime, timedelta
import os
from uuid import UUID, uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
import pytest

from app.endpoints import evals
from framework.database.connection import get_async_session
from framework.database.migration_models import Conversation, ConversationPart, ToolModel
from framework.registry import tool_registry
from framework.tools.tool import Tool
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


class TicketCount(BaseModel):
    count: int


async def test_template_uses_only_current_owned_result_and_invalid_mock_cannot_be_saved(requires_database):
    async def read_tickets() -> TicketCount:
        raise AssertionError("Authoring must never run a real tool")

    tool = tool_registry.register_tool(
        Tool(name=f"read_tickets_{uuid4().hex}", description="Tickets", func=read_tickets)
    )
    principal = authenticated_principal_fixture(user_id=f"template-{uuid4().hex}", tenant_name=os.environ["TENANT"])
    revision = datetime.utcnow() - timedelta(minutes=1)
    tool.updated_at = revision
    owned = f"conv_{uuid4().hex}"
    other = f"conv_{uuid4().hex}"
    async with get_async_session() as session:
        session.add(ToolModel(id=UUID(str(tool.id)), name=tool.name, source="system", is_active=True))
        session.add_all(
            [
                Conversation(id=owned, owner_user_id=principal.user_id),
                Conversation(id=other, owner_user_id="someone-else"),
            ]
        )
        await session.flush()
        session.add_all(
            [
                ConversationPart(
                    id=f"part_{uuid4().hex}",
                    conversation_id=conversation_id,
                    seq=index,
                    part_type="tool_response",
                    tool_name=tool.name,
                    status="completed",
                    output_data={"count": count},
                    started_at=started,
                    completed_at=started,
                )
                for index, (conversation_id, count, started) in enumerate(
                    [
                        (owned, 1, revision - timedelta(minutes=1)),
                        (owned, 7, revision + timedelta(seconds=1)),
                        (other, 99, revision + timedelta(seconds=2)),
                    ]
                )
            ]
        )
        await session.commit()
    app = FastAPI()
    app.include_router(evals.router, prefix="/api/v1")
    app.dependency_overrides[evals.get_current_principal] = lambda: principal
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        template = await client.get(f"/api/v1/evals/mock-tools/{tool.id}")
        assert template.status_code == 200, template.text
        value = template.json()
        assert value["source"] == "saved_result"
        assert value["response"] == {"count": 7}
        assert value["output_schema"]["properties"]["count"]["type"] == "integer"
        mock = {key: value[key] for key in ("tool_id", "tool_name", "contract_hash", "response")}
        question = {"turns": [{"question": "How many?", "expected_answer": "7"}], "tool_mocks": [mock]}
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
        tool.updated_at = revision + timedelta(minutes=2)
        after_revision = await client.get(f"/api/v1/evals/mock-tools/{tool.id}")
        assert after_revision.json()["source"] == "schema"
        assert after_revision.json()["response"] is None
