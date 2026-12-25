"""A provider tool-call id that repeats across conversations keeps each conversation's tool rows.

Providers do not promise globally unique tool-call ids: scripted providers and several open-weight models repeat
them. Every chat turn here runs through the real chat endpoint implementation, tool executor, tool registry and
PostgreSQL; only the LLM is scripted, and it returns the same tool-call id in two conversations of one tenant.
"""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from agentflow_core.agent_catalog import shared_registry
from agentflow_core.agents.agent import Agent
from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.agents.tool_executor import ToolExecutor
from agentflow_core.app import agent_chat_execution
from agentflow_core.app.conversations.conversation_trace_service import get_conversation_trace
from agentflow_core.app.endpoints import conversations
from agentflow_core.app.endpoints.conversation_principal import resolve_conversation_principal
from agentflow_core.app.endpoints.shared import BaseAgentRequest
from agentflow_core.batch.job_store import get_status, parse_job_metadata
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules
from agentflow_core.tools.runtime_context import ToolRuntimeSnapshot
from agentflow_core.tools.tool import Tool
from agentflow_core.utils.service_registry import ServiceRegistry
from agentflow_core.workers.background_execution import process_tool_job
from tests.fixtures.internal_proxy import configure_test_internal_proxy
from tests.fixtures.principals import (
    authenticated_principal_fixture,
    canonical_test_user_id,
    set_full_context_fixture,
)
from tests.integration.conftest import assign_calculator
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]

_QUESTION = "What is 1 + 2?"
_ARGUMENTS = {"number1": 1, "number2": 2, "operator": "+"}
_TOOL_RESULT = {"result": "Result: 3", "type": "string"}


class _RepeatingCallIdLLM(MockLLMService):
    """Answers every user turn with a tool call carrying the same provider tool-call id."""

    def __init__(self, call_id: str) -> None:
        super().__init__()
        self.call_id = call_id

    def _get_intelligent_response(self, messages, tools):
        latest_user_index = max(
            (index for index, message in enumerate(messages) if message.get("role") == "user"), default=-1
        )
        if any(message.get("role") == "tool" for message in messages[latest_user_index + 1 :]):
            return "It is 3.", None
        return None, [
            SimpleNamespace(
                id=self.call_id,
                function=SimpleNamespace(name="calculator", arguments=json.dumps(_ARGUMENTS)),
            )
        ]


async def test_repeated_provider_call_id_keeps_every_conversations_tool_rows(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a later conversation's tool rows are dropped, or land on an earlier conversation's rows,
    because the stored row identity is the provider's tool-call id instead of being scoped to the conversation."""
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    assert agent is not None
    await assign_calculator(agent.id)
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))
    call_id = f"call_repeated_{uuid4().hex}"
    ServiceRegistry.register("llm_service", _RepeatingCallIdLLM(call_id))
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"tool-call-id-reuse-{uuid4().hex}"),
        tenant_name=os.environ["TENANT"],
    )

    conversation_ids: list[str] = []
    for index in range(2):
        response = await agent_chat_execution.execute_agent_chat(
            request=BaseAgentRequest(message=_QUESTION, message_id=f"message_{index}_{uuid4().hex}", stream=False),
            id=agent.id,
            current_user=principal,
            credentials=None,
        )
        conversation_ids.append(response["conversation_id"])

    app = FastAPI()
    app.include_router(conversations.router, prefix="/api/v1")
    app.dependency_overrides[conversations.get_conversation_principal] = lambda: principal
    app.dependency_overrides[resolve_conversation_principal] = lambda: principal
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        timelines = [
            (await client.get(f"/api/v1/conversations/{conversation_id}/timeline")).json()
            for conversation_id in conversation_ids
        ]

    observed = []
    expected = []
    for conversation_id, timeline in zip(conversation_ids, timelines, strict=True):
        parts = await ConversationService.get_conversation_parts(conversation_id, limit=None)
        answers = [part for part in parts if part.part_type == "agent_text"]
        assert answers
        answer = max(answers, key=lambda part: part.seq)
        # The scripted LLM bypasses usage recording, so record the turn's one LLM call the way the provider path does.
        # The judge's trace hangs the conversation's parts off that call.
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                sa.text(
                    "INSERT INTO llm_usage_events (tenant_name, principal_type, provider, model_name, "
                    "pricing_version, conversation_id, call_id, accounting_contract_version, usage_event_digest) "
                    "VALUES (:tenant, 'human', 'openai', 'gpt-5.4-mini', 'test', :conversation_id, :call_id, 1, "
                    "encode(sha256(convert_to(:call_id, 'UTF8')), 'hex'))"
                ),
                {"tenant": os.environ["TENANT"], "conversation_id": conversation_id, "call_id": answer.root_call_id},
            )
        trace = await get_conversation_trace(conversation_id)
        observed.append(
            {
                "rows": [
                    (part.conversation_id, part.call_id, part.part_type, part.input_data, part.output_data)
                    for part in parts
                    if part.part_type in {"tool_request", "tool_response"}
                ],
                "timeline": [
                    (event["call_id"], event["type"], event["content"])
                    for message in timeline["messages"]
                    for event in message.get("unifiedEvents", [])
                    if event["call_type"] == "tool"
                ],
                "judge_trace": [
                    (child["call_id"], child["part_type"], child["input_data"], child["output_data"])
                    for call in trace["calls"]
                    for child in call["child_parts"]
                    if child["part_type"] in {"tool_request", "tool_response"}
                ],
            }
        )
        expected.append(
            {
                "rows": [
                    (conversation_id, call_id, "tool_request", _ARGUMENTS, None),
                    (conversation_id, call_id, "tool_response", None, _TOOL_RESULT),
                ],
                "timeline": [
                    (call_id, "start", {"input": _ARGUMENTS}),
                    (call_id, "end", {"result": _TOOL_RESULT["result"]}),
                ],
                "judge_trace": [
                    (call_id, "tool_request", _ARGUMENTS, None),
                    (call_id, "tool_response", None, _TOOL_RESULT),
                ],
            }
        )
    assert observed == expected


async def test_tool_call_whose_row_cannot_be_recorded_fails_the_turn(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a tool call whose request row cannot be written still lets the turn answer and report success.

    Row ids are unique per conversation, so a provider that repeats a call id inside one conversation cannot record
    the second call. The turn must fail rather than answer from a tool result the timeline and trace will never show.
    """
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    assert agent is not None
    await assign_calculator(agent.id)
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))
    call_id = f"call_repeated_{uuid4().hex}"
    ServiceRegistry.register("llm_service", _RepeatingCallIdLLM(call_id))
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"tool-call-id-reuse-{uuid4().hex}"),
        tenant_name=os.environ["TENANT"],
    )

    message_ids = [f"message_{index}_{uuid4().hex}" for index in range(2)]
    first = await agent_chat_execution.execute_agent_chat(
        request=BaseAgentRequest(message=_QUESTION, message_id=message_ids[0], stream=False),
        id=agent.id,
        current_user=principal,
        credentials=None,
    )
    conversation_id = first["conversation_id"]
    await agent_chat_execution.execute_agent_chat(
        request=BaseAgentRequest(
            message=_QUESTION, message_id=message_ids[1], conversation_id=conversation_id, stream=False
        ),
        id=agent.id,
        current_user=principal,
        credentials=None,
    )

    runs = await ConversationService.list_runs(conversation_id)
    assert sorted(
        (run.message_id, run.status, run.error_info["error_type"] if run.error_info else None) for run in runs
    ) == [
        (message_ids[0], "completed", None),
        (message_ids[1], "failed", "ToolExecutionPersistenceError"),
    ]
    parts = await ConversationService.get_conversation_parts(conversation_id, limit=None)
    assert [
        (part.call_id, part.part_type, part.output_data)
        for part in parts
        if part.part_type in {"tool_request", "tool_response"}
    ] == [
        (call_id, "tool_request", None),
        (call_id, "tool_response", _TOOL_RESULT),
    ]


async def test_repeated_provider_call_id_runs_every_conversations_background_tool(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a later conversation's non-blocking dispatch with a repeated provider call id is handed the earlier
    conversation's background job (so none of its own rows are written), or when the two background jobs cannot run
    side by side because their cancellation handles are keyed by the provider call id."""
    configure_test_internal_proxy(monkeypatch)
    principal = set_full_context_fixture(
        bearer_token=None,
        tenant_id=os.environ["TENANT"],
        user_id=canonical_test_user_id(f"background-call-id-reuse-{uuid4().hex}"),
    )
    running: list[str] = []
    both_running = asyncio.Event()

    async def background_label(label: str) -> dict[str, str]:
        running.append(label)
        if len(running) == 2:
            both_running.set()
        await asyncio.wait_for(both_running.wait(), timeout=10)
        return {"label": label}

    tool = Tool(
        name="background_label",
        description="Returns its label once both background jobs are running.",
        func=background_label,
        auth="service",
        supports_async=True,
    )
    agent = Agent(name="BackgroundCallIdReuseAgent")
    agent.register_tool(tool)
    call_id = f"call_repeated_{uuid4().hex}"

    dispatched: list[tuple[str, str, str]] = []
    for index in range(2):
        conversation = await ConversationService.create_conversation(
            title=f"Background call id reuse {index}", owner_user_id=principal.user_id
        )
        label = f"conversation {index}"
        context = ExecutionContext(
            call_id=f"root_{uuid4().hex}",
            stream=True,
            verbose=True,
            conversation_id=conversation.id,
            message_id=f"message_{index}_{uuid4().hex}",
            conversation_history=[],
        )
        executor = ToolExecutor(
            tool_manager=agent.tool_manager, memory_manager=agent.memory_manager, agent_name=agent.name
        )
        tool_call = {
            "id": call_id,
            "type": "function",
            "function": {"name": tool.name, "arguments": json.dumps({"label": label, "blocking": False})},
        }
        async with standalone_conversation_writer(
            conversation_id=conversation.id,
            call_id=context.call_id,
            parent_call_id=context.parent_call_id,
            user_id=principal.user_id,
            message_id=context.message_id,
            agent_id=agent._db_agent_id,
        ) as run:
            assert run is not None
            with bind_response_root(context.call_id):
                async for _event in executor.execute(tool_calls=[tool_call], context=context, content=""):
                    pass
                assert await settle_conversation_run(run_id=run.id, status="completed") is None
        (task,) = context.get_custom_metrics()["background_tasks"]
        dispatched.append((conversation.id, label, task["task_id"]))

    async def run_background_job(task_id: str) -> None:
        config = parse_job_metadata(await get_status(task_id))["config"]
        await process_tool_job(
            job_id=task_id,
            tool_obj=tool,
            raw_args=config["raw_args"],
            tool_call_id=config["tool_call_id"],
            tool_name=config["tool_name"],
            conversation_id=config["conversation_id"],
            message_id=config["message_id"],
            parent_call_id=config["parent_call_id"],
            root_call_id=config["root_call_id"],
            runtime_snapshot=ToolRuntimeSnapshot.from_payload(config["tool_runtime"]),
        )

    await asyncio.gather(*(run_background_job(task_id) for task_id in dict.fromkeys(t for _, _, t in dispatched)))

    observed = []
    expected = []
    for conversation_id, label, task_id in dispatched:
        job = await get_status(task_id)
        parts = await ConversationService.get_conversation_parts(conversation_id, limit=None)
        observed.append(
            {
                "job": (parse_job_metadata(job)["config"]["conversation_id"], job["status"]),
                "rows": [
                    (part.call_id, part.part_type, part.status, part.input_data, part.output_data)
                    for part in parts
                    if part.part_type in {"tool_request", "tool_response"}
                ],
            }
        )
        arguments = {"label": label, "blocking": False}
        expected.append(
            {
                "job": (conversation_id, "completed"),
                "rows": [
                    (call_id, "tool_request", "completed", arguments, None),
                    (call_id, "tool_response", "completed", None, {"label": label}),
                ],
            }
        )
    assert observed == expected
