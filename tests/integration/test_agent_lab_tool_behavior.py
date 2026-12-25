"""Lab lane recovery executes explicit live effects once and never substitutes missing isolated fixtures."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

from fastapi import Request
import pytest
import sqlalchemy as sa

from agentflow_core.agent_lab.conversations import agent_lab_lane_job_id
from agentflow_core.app.endpoints import agent_lab, agent_lab_session_state
from agentflow_core.app.job_runtimes import register_app_job_runtimes
from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.migration_models import AgentSubagents
from agentflow_core.evals.tool_behavior import EvaluationToolMock, ToolBehavior, tool_contract_hash
from agentflow_core.llm.providers import litellm_transport
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.runtime_context import ToolRuntimeContext
from agentflow_core.tools.tool import Tool
from agentflow_core.tools.tool_service import ToolService
from tests.fixtures.internal_proxy import configure_test_internal_proxy
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_agent_lab_durable_dispatch import drain_lane_worker, fake_lab_provider  # noqa: F401
from tests.integration.test_chat_turn_admission import OWNER, chat  # noqa: F401
from tests.integration.test_manager_wait_runtime import _function_call

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]


@pytest.mark.parametrize(
    ("kind", "behavior"),
    [
        pytest.param(kind, behavior, id=f"{behavior}-{kind}")
        for kind, behavior in [
            ("agent", "fixture"),
            ("sub_agent", "fixture"),
            ("agent", "missing"),
            ("sub_agent", "missing"),
            ("agent", "live"),
            ("sub_agent", "live"),
            ("agent", "changed"),
            ("queued_child", "missing"),
        ]
    ],
)
async def test_recorded_lab_policy_reaches_cold_root_and_subagent_and_replays_without_another_effect(
    chat,  # noqa: F811
    fake_lab_provider,  # noqa: F811
    monkeypatch,
    isolate_tool_registry,
    kind,
    behavior,  # noqa: F811
):

    tenant = get_current_tenant()
    owner = authenticated_principal_fixture(user_id=OWNER, tenant_name=tenant, token_scopes=("agentflow:admin",))
    _, parent_id, _ = chat
    db = await get_database()
    agent_id = parent_id
    child = None
    if kind in {"sub_agent", "queued_child"}:
        child = await AgentCatalogStore(db).create_agent(
            AgentConfig(
                id=f"lab_effect_child_{uuid4().hex}",
                name=f"LabEffectChild{uuid4().hex}",
                is_system_agent=False,
                llm_config={"model": "openai/gpt-5.4"},
            )
        )
        if kind == "sub_agent":
            agent_id = child.id
        async with db.async_session_factory() as session, session.begin():
            session.add(AgentSubagents(parent_id=parent_id, child_id=child.id))
    sink = sa.Table(
        "lab_effect_sink_" + uuid4().hex, sa.MetaData(), sa.Column("operation_key", sa.Text, primary_key=True)
    )
    async with db.async_session_factory() as session, session.begin():
        await session.execute(sa.schema.CreateTable(sink))

    async def effect(*, runtime: ToolRuntimeContext) -> dict[str, str]:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(sa.insert(sink).values(operation_key=runtime.execution.idempotency_key))
        return {"status": "live sink received action"}

    tool = Tool(
        name=f"lab_effect_{uuid4().hex[:8]}",
        description="Local harmless effect sink",
        func=effect,
        auth="service",
        side_effects="once",
        supports_async=True,
    )
    isolate_tool_registry()
    tool_registry.register_tool(tool)
    await tenant_tools.sync_system_tools_to_db(db)
    row = await ToolService.get_tool_by_name(tool.name)
    assert row is not None
    assert await AgentCatalogStore(db).assign_tool_to_agent(child.id if kind == "queued_child" else agent_id, row.id)
    if kind == "agent" and behavior == "fixture":
        catalog = await agent_lab.get_agent_lab_mock_tool_catalog(
            Request({"type": "http", "headers": [], "query_string": b""}),
            limit=250,
            offset=0,
            cursor=None,
            current_user=owner,
        )
        [contract] = [entry for entry in catalog.tools if entry.tool_id == row.id]
        assert contract.tool_name == tool.name
        assert contract.contract_hash == tool_contract_hash(tool)
        assert contract.side_effects == "once"
        assert contract.output_schema["type"] == "object"
    mocks = (
        []
        if behavior != "fixture"
        else [
            EvaluationToolMock(
                tool_id=row.id,
                tool_name=tool.name,
                contract_hash=tool_contract_hash(tool),
                response={"status": "explicit saved fixture; no action delivered"},
            )
        ]
    )
    policy = ToolBehavior(mode="live" if behavior == "live" else "isolated", tool_mocks=mocks)
    saved = await agent_lab.create_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(
            candidate_ids=[agent_id],
            title="Recorded tool policy",
            tool_behavior=policy,
        ),
        owner,
    )
    calls = []

    async def provider(**kwargs):
        calls.append(kwargs)
        prior = any(item.get("type") == "function_call_output" for item in kwargs["input"])
        if prior:
            events = [SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Probe finished.")]
        else:
            offered = {entry["name"] for entry in kwargs.get("tools", [])}
            if kind == "queued_child" and child.name in offered:
                events = _function_call(0, child.name, {"message": "Run the effect probe.", "blocking": False})
            elif behavior == "missing":
                assert tool.name not in offered
                events = [
                    SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Probe unavailable.")
                ]
            else:
                assert tool.name in offered
                events = _function_call(0, tool.name, {})

        async def chunks():
            response = SimpleNamespace(
                id=f"resp_{uuid4().hex}",
                status="completed",
                output=[],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )
            yield SimpleNamespace(type="response.created", response=response)
            for event in events:
                yield event
            yield SimpleNamespace(type="response.completed", response=response)

        return chunks()

    monkeypatch.setattr(litellm_transport.litellm, "aresponses", provider)
    request = agent_lab_session_state.AgentLabCreateMessageRequest(
        message="Run the effect probe.", request_id=str(uuid4())
    )
    message = (await agent_lab.create_agent_lab_message(request, saved.id, owner)).message
    assert message.tool_behavior == policy
    assert (await agent_lab.create_agent_lab_message(request, saved.id, owner)).message.id == message.id
    if behavior == "changed":
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                sa.text(
                    "UPDATE conversation_parts SET extra_metadata=jsonb_set(extra_metadata, "
                    "'{tool_behavior,mode}', '\"live\"'::jsonb) WHERE id=:id"
                ),
                {"id": message.id},
            )
        await drain_lane_worker(tenant)
        from agentflow_core.batch.job_store import get_status

        candidate = saved.candidates[0]
        status = await get_status(agent_lab_lane_job_id(candidate.conversation_id, message.responses[0].message_id))
        assert status["status"] == "failed", status
        assert "configuration changed" in status["error"]
        assert calls == []
        async with db.async_session_factory() as session:
            assert await session.scalar(sa.select(sa.func.count()).select_from(sink)) == 0
        return
    if kind == "queued_child":
        from agentflow_core.batch.job_store import get_status
        from agentflow_core.workers.batch_worker import BatchJobWorker

        configure_test_internal_proxy(monkeypatch)
        register_app_job_runtimes()
        worker = BatchJobWorker(tenant=tenant)
        lane_id = agent_lab_lane_job_id(saved.candidates[0].conversation_id, message.responses[0].message_id)
        try:
            async with asyncio.timeout(45):
                while True:
                    await worker.poll()
                    status = await get_status(lane_id)
                    assert status["status"] != "failed", status
                    # The child's completion commits an outbox row; the root's follow-up job exists only once that
                    # row is applied, so the work is finished when neither is left.
                    async with db.async_session_factory() as session:
                        pending = await session.scalar(
                            sa.text(
                                "SELECT (SELECT count(*) FROM batch_jobs WHERE status IN ('queued','processing'))"
                                " + (SELECT count(*) FROM persistence_outbox"
                                " WHERE handler='trigger_background_follow_up' AND state IN ('pending','claimed'))"
                            )
                        )
                    if status["status"] == "completed" and pending == 0:
                        break
                    await asyncio.sleep(0.05)
        finally:
            await worker.shutdown_background_tasks()
    else:
        await drain_lane_worker(tenant)
    candidate = saved.candidates[0]
    runs = await ConversationService.list_runs(candidate.conversation_id, message_id=message.responses[0].message_id)
    assert len(runs) == 1 and runs[0].status == "completed", runs
    if kind == "queued_child":
        assert len(calls) >= 3  # Root dispatch, child answer and parent follow-up.
    async with db.async_session_factory() as session:
        count = await session.scalar(sa.select(sa.func.count()).select_from(sink))
    assert count == (1 if behavior == "live" else 0)
    parts = await ConversationService.get_conversation_parts(candidate.conversation_id, limit=None)
    responses = [part for part in parts if part.part_type == "tool_response" and part.tool_name == tool.name]
    assert len(responses) == (0 if behavior == "missing" else 1)
    if behavior == "missing":
        assert calls
        assert all(tool.name not in {entry["name"] for entry in call.get("tools", [])} for call in calls)
    if behavior == "fixture":
        assert responses[0].output_data == mocks[0].response
    job_id = agent_lab_lane_job_id(candidate.conversation_id, message.responses[0].message_id)
    # Reconstruct the accepted-but-unacknowledged queue state after a process dies following run completion.
    async with db.async_session_factory() as session, session.begin():
        await session.execute(sa.text("UPDATE batch_jobs SET status='queued' WHERE id=:id"), {"id": job_id})
    model_count = len(calls)
    await drain_lane_worker(tenant)
    assert len(calls) == model_count
    async with db.async_session_factory() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(sink)) == count
