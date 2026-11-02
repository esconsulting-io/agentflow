"""Ordinary chat pays nothing for the background manager runtime.

The real non-stream ``/chat`` endpoint over real PostgreSQL and Redis; only the provider SDK is substituted.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy import event

from framework.agents.manager_wait import _UNFINISHED_CHILDREN_SQL
from framework.database.connection import get_database
from framework.models.agent_models import AgentConfig
from framework.utils.async_tasks import drain_background_tasks
from tests.integration.test_chat_turn_admission import _post, chat  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_root_chat_with_child_agents_runs_no_manager_wait_and_sends_no_delegation_position(chat, monkeypatch):  # noqa: F811
    """Fails if a root chat turn queries for background children or sends a manager's delegation position."""
    from config import settings as config_settings
    from framework.budget.funder_runtime import close_funder_runtime, start_funder_runtime
    from framework.llm import litellm_service
    from framework.utils import redis_pool

    url = os.environ.get("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
    monkeypatch.setenv("REDIS_URL", url)
    monkeypatch.setattr(config_settings, "REDIS_URL", url)
    monkeypatch.setattr(litellm_service, "REDIS_URL", url)
    await close_funder_runtime()
    await start_funder_runtime()
    client, agent_id, conversation_id = chat
    db = await get_database()
    child_id = f"chat_cost_child_{uuid.uuid4().hex}"
    child_name = f"ChatCostChild_{uuid.uuid4().hex[:12]}"
    await db.create_agent(
        AgentConfig(
            id=child_id,
            name=child_name,
            is_system_agent=False,
            enable_reflection=False,
            llm_config={"model": "openai/gpt-5.4"},
        )
    )
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("INSERT INTO agent_subagents (parent_id, child_id, is_active) VALUES (:parent, :child, true)"),
            {"parent": agent_id, "child": child_id},
        )
        await session.commit()
    requests: list[dict] = []

    async def provider(**kwargs):
        requests.append(kwargs)

        async def chunks():
            response = SimpleNamespace(
                id=f"resp_{uuid.uuid4().hex}",
                status="completed",
                output=[],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )
            yield SimpleNamespace(type="response.created", response=response)
            yield SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Done.")
            yield SimpleNamespace(type="response.completed", response=response)

        return chunks()

    monkeypatch.setattr(litellm_service._litellm_any, "aresponses", provider)
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    engine = db.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        for _turn in range(2):
            response = await _post(client, agent_id, conversation_id, f"up_{uuid.uuid4().hex[:12]}", stream=False)
            assert response.status_code == 200, response.text
            await drain_background_tasks(timeout=30)
    finally:
        event.remove(engine, "before_cursor_execute", record)
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM agent_subagents WHERE child_id=:child"), {"child": child_id})
            await session.commit()
        await db.delete_agent(child_id)
        await litellm_service.close_litellm_request_cache()
        await close_funder_runtime()
        await redis_pool.close_shared_redis()

    assert len(requests) == 2
    assert child_name in {tool.get("name") for tool in requests[0]["tools"]}
    assert not any("delegation_position" in str(request["input"]) for request in requests)
    marker = "FROM batch_jobs child"
    assert marker in _UNFINISHED_CHILDREN_SQL.text
    assert not any(marker in statement for statement in statements)
