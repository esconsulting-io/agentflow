"""Ordinary chat pays nothing for the background manager runtime.

The real non-stream ``/chat`` endpoint over real PostgreSQL and Redis; only the provider SDK is substituted.
"""

from __future__ import annotations

import uuid

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event

from app.endpoints import execution as execution_endpoint, shared as shared_endpoint
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.batch.job_store import _UNFINISHED_CHILDREN_SQL
from framework.database.connection import get_database
from framework.utils.async_tasks import drain_background_tasks
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_chat_turn_admission import _post

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest_asyncio.fixture
async def funded_chat(funded_agent_runtime):
    """A funded, disposable chat client with a real root and child agent."""
    state = funded_agent_runtime
    app = FastAPI()
    app.include_router(execution_endpoint.router, prefix="/api/v1")
    principal = authenticated_principal_fixture(user_id=state.owner, tenant_name=state.tenant)
    app.dependency_overrides[execution_endpoint.get_current_principal] = lambda: principal
    try:
        previous_registry = shared_endpoint.get_agent_registry()
    except RuntimeError:
        previous_registry = None
    shared_endpoint.set_agent_registry(DatabaseBackedRegistry())
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            yield client, state
    finally:
        shared_endpoint.set_agent_registry(previous_registry)


async def test_root_chat_with_child_agents_runs_no_manager_wait_and_sends_no_delegation_position(
    funded_chat,
):
    """Fails if a root chat turn queries for background children or sends a manager's delegation position."""
    client, state = funded_chat
    db = await get_database()
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    engine = db.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        for _turn in range(2):
            response = await _post(client, state.agent_id, state.cid, f"up_{uuid.uuid4().hex[:12]}", stream=False)
            assert response.status_code == 200, response.text
            await drain_background_tasks(timeout=30)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert len(state.provider_calls) == 2
    assert state.child_name in {tool.get("name") for tool in state.provider_calls[0]["tools"]}
    assert not any("delegation_position" in str(request["input"]) for request in state.provider_calls)
    marker = "FROM batch_jobs child"
    assert marker in _UNFINISHED_CHILDREN_SQL.text
    assert not any(marker in statement for statement in statements)
