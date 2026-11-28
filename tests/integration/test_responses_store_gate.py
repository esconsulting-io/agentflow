"""Real LiteLLM Responses requests against a local server prove what a tool loop sends for each ``store`` setting."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
import os
from typing import Any

from aiohttp import web
import pytest

from framework.agents._models import LLMCallOverrides, RuntimeContextInvariants, TurnState, _RunState
from framework.agents.agent import Agent
from framework.agents.history_rebuilder import rebuild
from framework.agents.response_chain import ResponseChainManager, _resolve_provider
from framework.agents.tool_executor import ToolExecutor
from framework.context.tool_context import clear_context
from framework.database.base import ConversationPartData
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.llm import litellm_service as litellm_service_module
from framework.llm.litellm_service import LiteLLMService, close_llm_counter_redis
from framework.models.enums import MessageRole
from framework.models.executable import EventType, ExecutionContext
from framework.services.conversation_service import ConversationService
from framework.services.tenant_llm_service import get_tenant_llm_service
from framework.tools.tool import Tool
from framework.utils.async_tasks import drain_background_tasks
from framework.utils.datetime_utils import utc_now_naive
from tests.fixtures.conversation_history import insert_historical_conversation_parts
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.fixtures.tenant_model_policy import clear_default_council_models

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]

OPENAI_MODEL = "openai/gpt-5.4-mini"
XAI_MODEL = "xai/grok-4.7"
USER_ID = "auth0|responses-store-gate-test"
TEST_REDIS_URL = os.getenv("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
ENCRYPTED_REASONING = ["reasoning.encrypted_content"]


def lookup_record() -> str:
    """Look up a record."""
    return "record 42"


def _usage() -> dict[str, Any]:
    return {
        "input_tokens": 12,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": 3,
        "output_tokens_details": {"reasoning_tokens": 2},
        "total_tokens": 15,
        "cost_in_usd_ticks": 1_000,
    }


def _reasoning_item(item_id: str) -> dict[str, Any]:
    return {"type": "reasoning", "id": item_id, "summary": [], "encrypted_content": f"enc_{item_id}"}


def _tool_call_item(call_id: str) -> dict[str, Any]:
    return {
        "type": "function_call",
        "id": f"fc_{call_id}",
        "call_id": call_id,
        "name": "lookup_record",
        "arguments": "{}",
        "status": "completed",
    }


def _message_item(text: str) -> dict[str, Any]:
    return {
        "type": "message",
        "id": f"msg_{abs(hash(text))}",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


class _ScriptedResponse:
    def __init__(self, response_id: str, output: list[dict[str, Any]]):
        self.response_id = response_id
        self.output = output

    def _response(self, model: str, status: str) -> dict[str, Any]:
        body: dict[str, Any] = {
            "id": self.response_id,
            "object": "response",
            "created_at": 1_790_000_000,
            "model": model,
            "status": status,
            "output": self.output if status == "completed" else [],
        }
        if status == "completed":
            body["usage"] = _usage()
        return body

    async def write(self, stream: web.StreamResponse, model: str) -> None:
        seq = 0

        async def send(event: dict[str, Any]) -> None:
            nonlocal seq
            event["sequence_number"] = seq
            seq += 1
            await stream.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())

        await send({"type": "response.created", "response": self._response(model, "in_progress")})
        for index, item in enumerate(self.output):
            pending = {**item, "status": "in_progress"}
            if item["type"] == "message":
                pending["content"] = []
            if item["type"] == "function_call":
                pending["arguments"] = ""
            await send({"type": "response.output_item.added", "output_index": index, "item": pending})
            if item["type"] == "message":
                await send(
                    {
                        "type": "response.output_text.delta",
                        "item_id": item["id"],
                        "output_index": index,
                        "content_index": 0,
                        "delta": item["content"][0]["text"],
                    }
                )
            if item["type"] == "function_call":
                await send(
                    {
                        "type": "response.function_call_arguments.delta",
                        "item_id": item["id"],
                        "output_index": index,
                        "delta": item["arguments"],
                    }
                )
                await send(
                    {
                        "type": "response.function_call_arguments.done",
                        "item_id": item["id"],
                        "output_index": index,
                        "arguments": item["arguments"],
                    }
                )
            await send({"type": "response.output_item.done", "output_index": index, "item": item})
        await send({"type": "response.completed", "response": self._response(model, "completed")})


@asynccontextmanager
async def _scripted_provider(
    responses: list[_ScriptedResponse], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[list[dict[str, Any]]]:
    """Serve one scripted SSE body per POST /v1/responses and record each request body."""
    requests: list[dict[str, Any]] = []
    scripted = list(responses)

    async def handle(request: web.Request) -> web.StreamResponse:
        body = await request.json()
        requests.append(body)
        if not scripted:
            raise web.HTTPInternalServerError(text="unexpected extra provider request")
        if body.get("previous_response_id") is not None and body.get("store") is False:
            raise web.HTTPBadRequest(text="previous_response_not_found")
        stream = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await stream.prepare(request)
        await scripted.pop(0).write(stream, body["model"])
        return stream

    app = web.Application()
    app.router.add_post("/v1/responses", handle)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{port}/v1")
    monkeypatch.setenv("XAI_API_BASE", f"http://127.0.0.1:{port}/v1")
    try:
        yield requests
        assert scripted == [], "the agent sent fewer provider requests than scripted"
    finally:
        await runner.cleanup()


async def _prepare_tenant(processing_tenant: str, model: str, monkeypatch: pytest.MonkeyPatch) -> None:
    await clear_default_council_models(processing_tenant)
    await get_tenant_llm_service().set_model_availability(
        processing_tenant,
        disabled_providers=[],
        enabled_models=[model],
        updated_by=canonical_test_user_id(USER_ID),
    )
    await close_llm_counter_redis()
    monkeypatch.setenv("REDIS_URL", TEST_REDIS_URL)
    monkeypatch.setattr(litellm_service_module, "REDIS_URL", TEST_REDIS_URL)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-responses-store-gate")
    monkeypatch.setenv("XAI_API_KEY", "xai-test-responses-store-gate")


async def _run_turn(
    *,
    model: str,
    user_input: str,
    prior_history: list[dict[str, Any]],
    custom_metrics: dict[str, Any],
    processing_tenant: str,
    funded_processing_tenant,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str = "lookup_record",
) -> tuple[list, ExecutionContext]:
    agent = Agent(
        name="ResponsesStoreGateAgent",
        llm_service=LiteLLMService(),
        llm_config={"model": model, "max_tokens": 4096},
        max_turns=4,
    )
    agent.register_tool(Tool(name=tool_name, description="Look up a record", func=lookup_record))
    run_context: dict[str, ExecutionContext] = {}

    async def _prepare_run(**kwargs):  # noqa: ANN003
        context: ExecutionContext = kwargs["context"]
        context.conversation_history[:0] = prior_history
        context.conversation_history.append({"role": MessageRole.USER, "content": kwargs["input"]})
        context.custom_metrics.update(custom_metrics)
        run_context["context"] = context
        return _RunState(
            request_context=RuntimeContext(memory_enabled=False, agent_invocation_mode=AgentInvocationMode.DIRECT),
            response_chain=ResponseChainManager(context, provider=_resolve_provider(model), model=model),
            executor=ToolExecutor(
                tool_manager=agent.tool_manager,
                memory_manager=agent.memory_manager,
                agent_name=agent.name,
                allowed_tool_names={tool_name},
            ),
            params=LLMCallOverrides(),
            system_messages=[],
            tools=agent.tool_manager.get_openai_tools(),
            injection_invariants=RuntimeContextInvariants(),
            max_turns=4,
            turn_state=TurnState(),
            llmobs_handle=None,
            execution_start=0.0,
        )

    monkeypatch.setattr(agent, "_prepare_run", _prepare_run)
    set_full_context_fixture(
        bearer_token=None,
        tenant_id=processing_tenant,
        user_id=USER_ID,
        auth_principal=authenticated_principal_fixture(
            user_id=USER_ID, tenant_name=processing_tenant, runtime_budget_context=funded_processing_tenant[0]
        ),
    )
    try:
        events = [event async for event in agent.run(user_input, stream=True, verbose=True, call_id="store_gate")]
        await drain_background_tasks(timeout=5.0)
    finally:
        clear_context()
        await close_llm_counter_redis()
    return events, run_context["context"]


def _errors(events: list) -> list:
    return [event for event in events if event.type == EventType.ERROR]


def _tool_loop_item_types(request: dict[str, Any]) -> list[str]:
    """Input item types other than role messages (developer, user, and assistant text)."""
    return [item["type"] for item in request["input"] if item.get("type") not in (None, "message")]


def _reasoning_inputs(request: dict[str, Any]) -> list[dict[str, Any]]:
    return [item for item in request["input"] if item.get("type") == "reasoning"]


@pytest.mark.asyncio
@pytest.mark.parametrize("model", [OPENAI_MODEL, XAI_MODEL])
async def test_unstored_responses_send_full_history_with_encrypted_reasoning(
    model, processing_tenant, funded_processing_tenant, monkeypatch
):
    monkeypatch.setenv("LLM_RESPONSES_STORE", "false")
    await _prepare_tenant(processing_tenant, model, monkeypatch)
    turn_one = [
        _ScriptedResponse("resp_1", [_reasoning_item("rs_1"), _tool_call_item("call_1")]),
        _ScriptedResponse("resp_2", [_reasoning_item("rs_2"), _tool_call_item("call_2")]),
        _ScriptedResponse("resp_3", [_message_item("Record 42 found.")]),
    ]
    async with _scripted_provider(turn_one, monkeypatch) as requests:
        events, context = await _run_turn(
            model=model,
            user_input="Find the record.",
            prior_history=[],
            custom_metrics={},
            processing_tenant=processing_tenant,
            funded_processing_tenant=funded_processing_tenant,
            monkeypatch=monkeypatch,
        )

    assert _errors(events) == []
    assert len(requests) == 3
    for request in requests:
        assert "previous_response_id" not in request
        assert request["store"] is False
        assert request["include"] == ENCRYPTED_REASONING
    assert _tool_loop_item_types(requests[1]) == ["reasoning", "function_call", "function_call_output"]
    assert _tool_loop_item_types(requests[2]) == [
        "reasoning",
        "function_call",
        "function_call_output",
        "reasoning",
        "function_call",
        "function_call_output",
    ]
    assert [(item["id"], item["encrypted_content"]) for item in _reasoning_inputs(requests[2])] == [
        ("rs_1", "enc_rs_1"),
        ("rs_2", "enc_rs_2"),
    ]
    assert "last_response_id" not in context.custom_metrics

    turn_two = [_ScriptedResponse("resp_4", [_message_item("Still record 42.")])]
    async with _scripted_provider(turn_two, monkeypatch) as second_requests:
        events, context = await _run_turn(
            model=model,
            user_input="Which record was it?",
            prior_history=[message for message in context.conversation_history if message["role"] != "system"],
            custom_metrics=dict(context.custom_metrics),
            processing_tenant=processing_tenant,
            funded_processing_tenant=funded_processing_tenant,
            monkeypatch=monkeypatch,
        )

    assert _errors(events) == []
    [second_turn] = second_requests
    assert "previous_response_id" not in second_turn
    assert second_turn["store"] is False
    assert second_turn["include"] == ENCRYPTED_REASONING
    assert [item.get("call_id") for item in second_turn["input"] if item.get("type") == "function_call"] == [
        "call_1",
        "call_2",
    ]
    assert second_turn["input"][-1]["role"] == "user"
    assert "last_response_id" not in context.custom_metrics


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "include"),
    [(OPENAI_MODEL, ENCRYPTED_REASONING), (XAI_MODEL, ENCRYPTED_REASONING)],
)
async def test_stored_responses_chain_the_tool_loop(
    model, include, processing_tenant, funded_processing_tenant, monkeypatch
):
    monkeypatch.delenv("LLM_RESPONSES_STORE", raising=False)
    await _prepare_tenant(processing_tenant, model, monkeypatch)
    script = [
        _ScriptedResponse("resp_1", [_reasoning_item("rs_1"), _tool_call_item("call_1")]),
        _ScriptedResponse("resp_2", [_message_item("Record 42 found.")]),
    ]
    async with _scripted_provider(script, monkeypatch) as requests:
        events, context = await _run_turn(
            model=model,
            user_input="Find the record.",
            prior_history=[],
            custom_metrics={},
            processing_tenant=processing_tenant,
            funded_processing_tenant=funded_processing_tenant,
            monkeypatch=monkeypatch,
        )

    assert _errors(events) == []
    first, chained = requests
    assert "previous_response_id" not in first
    assert "store" not in first and "store" not in chained
    assert first.get("include") == include
    assert chained.get("include") == include
    assert chained["previous_response_id"] == "resp_1"
    assert [item.get("type") for item in chained["input"]] == ["function_call_output"]
    recorded_id = context.custom_metrics["last_response_id"]
    assert base64.b64decode(recorded_id.removeprefix("resp_")).decode().endswith("response_id:resp_2")


@pytest.mark.asyncio
async def test_unstored_response_chain_never_persists_a_response_id(processing_tenant, monkeypatch):
    monkeypatch.setenv("LLM_RESPONSES_STORE", "false")
    conversation = await ConversationService.create_conversation(owner_user_id=canonical_test_user_id(USER_ID))
    await ConversationService.set_last_response_id(conversation.id, "resp_stored_earlier", "openai", OPENAI_MODEL)
    context = ExecutionContext(call_id="store_gate_chain", conversation_id=conversation.id)
    chain = ResponseChainManager(context, provider=_resolve_provider(OPENAI_MODEL), model=OPENAI_MODEL)

    await chain.load(history_has_interrupted_turn=False)
    assert chain.prepare_metadata() == {}
    await chain.record({"response_id": "resp_unstored"})
    await chain.drain_persistence()

    assert chain.prepare_metadata() == {}
    assert "last_response_id" not in context.custom_metrics
    persisted = await ConversationService.get_last_response_id(conversation.id, provider="openai", model=OPENAI_MODEL)
    assert persisted is None


@pytest.mark.asyncio
async def test_replayed_artifact_revision_sends_its_elided_arguments_as_valid_responses_json(
    processing_tenant, funded_processing_tenant, monkeypatch
):
    """Fails when a completed update_artifact call replays its full content body, when a failed call loses the
    arguments the model must correct, or when elided arguments are not JSON the Responses provider accepts."""
    monkeypatch.setenv("LLM_RESPONSES_STORE", "false")
    await _prepare_tenant(processing_tenant, OPENAI_MODEL, monkeypatch)
    conversation = await ConversationService.create_conversation(owner_user_id=canonical_test_user_id(USER_ID))
    started_at = utc_now_naive()
    body = "Quarterly body " * 400
    call = {
        "artifact_id": "art_replayed",
        "expected_content_hash": "a" * 64,
        "content": {"title": "Q3", "content": body},
    }
    await insert_historical_conversation_parts(
        ConversationPartData(
            id=f"{conversation.id}-user",
            conversation_id=conversation.id,
            part_type="user",
            seq=1,
            content="Rewrite the report.",
            started_at=started_at,
        ),
        ConversationPartData(
            id=f"{conversation.id}-request",
            conversation_id=conversation.id,
            part_type="tool_request",
            seq=2,
            call_id="call_revise",
            parent_call_id="root_1",
            root_call_id="root_1",
            tool_name="update_artifact",
            input_data=call,
            status="running",
            started_at=started_at,
        ),
        ConversationPartData(
            id=f"{conversation.id}-response",
            conversation_id=conversation.id,
            part_type="tool_response",
            seq=3,
            call_id="call_revise",
            parent_call_id="root_1",
            root_call_id="root_1",
            tool_name="update_artifact",
            output_data={"saved": True, "artifact_ids": ["art_replayed"], "content_hash": "b" * 64},
            status="completed",
            started_at=started_at,
            completed_at=started_at,
        ),
        ConversationPartData(
            id=f"{conversation.id}-failed-request",
            conversation_id=conversation.id,
            part_type="tool_request",
            seq=4,
            call_id="call_rejected",
            parent_call_id="root_1",
            root_call_id="root_1",
            tool_name="update_artifact",
            input_data={**call, "content": {"title": "Q3", "content": "Rejected body"}},
            status="running",
            started_at=started_at,
        ),
        ConversationPartData(
            id=f"{conversation.id}-failed-response",
            conversation_id=conversation.id,
            part_type="tool_response",
            seq=5,
            call_id="call_rejected",
            parent_call_id="root_1",
            root_call_id="root_1",
            tool_name="update_artifact",
            output_data={"error_type": "ArtifactContentChanged", "error_message": "Artifact content changed."},
            status="failed",
            started_at=started_at,
            completed_at=started_at,
        ),
        ConversationPartData(
            id=f"{conversation.id}-agent",
            conversation_id=conversation.id,
            part_type="agent_text",
            seq=6,
            call_id="root_1",
            content="Rewritten.",
            started_at=started_at,
        ),
    )
    history = await rebuild(conversation.id)

    async with _scripted_provider([_ScriptedResponse("resp_1", [_message_item("Done.")])], monkeypatch) as requests:
        events, _context = await _run_turn(
            model=OPENAI_MODEL,
            user_input="Thanks.",
            prior_history=[message for message in history if message["role"] != "system"],
            custom_metrics={},
            processing_tenant=processing_tenant,
            funded_processing_tenant=funded_processing_tenant,
            monkeypatch=monkeypatch,
        )

    assert _errors(events) == []
    [request] = requests
    function_call, rejected_call = [item for item in request["input"] if item.get("type") == "function_call"]
    assert (function_call["call_id"], function_call["name"]) == ("call_revise", "update_artifact")
    assert json.loads(rejected_call["arguments"])["content"] == {"title": "Q3", "content": "Rejected body"}
    assert json.loads(function_call["arguments"]) == {
        "artifact_id": "art_replayed",
        "expected_content_hash": "a" * 64,
        "content": "[elided from history: saved in artifact art_replayed; read_artifact returns the current content]",
    }
    assert "Quarterly body" not in json.dumps(request)


@pytest.mark.asyncio
async def test_a_replayed_call_uses_the_alias_its_tool_is_advertised_under(
    processing_tenant, funded_processing_tenant, monkeypatch
):
    """Fails when a stored call to a tool whose runtime name is not a provider function name replays under that
    runtime name instead of the alias the same request advertises for the tool."""
    monkeypatch.setenv("LLM_RESPONSES_STORE", "false")
    await _prepare_tenant(processing_tenant, OPENAI_MODEL, monkeypatch)
    conversation = await ConversationService.create_conversation(owner_user_id=canonical_test_user_id(USER_ID))
    started_at = utc_now_naive()
    tool_name = "Record Lookup"
    common = {
        "conversation_id": conversation.id,
        "call_id": "call_lookup",
        "parent_call_id": "root_1",
        "root_call_id": "root_1",
        "tool_name": tool_name,
        "started_at": started_at,
    }
    await insert_historical_conversation_parts(
        ConversationPartData(
            id=f"{conversation.id}-user",
            conversation_id=conversation.id,
            part_type="user",
            seq=1,
            content="Find the record.",
            started_at=started_at,
        ),
        ConversationPartData(
            id=f"{conversation.id}-request",
            part_type="tool_request",
            seq=2,
            input_data={},
            status="running",
            **common,
        ),
        ConversationPartData(
            id=f"{conversation.id}-response",
            part_type="tool_response",
            seq=3,
            output_data={"record": 42},
            status="completed",
            completed_at=started_at,
            **common,
        ),
        ConversationPartData(
            id=f"{conversation.id}-agent",
            conversation_id=conversation.id,
            part_type="agent_text",
            seq=4,
            call_id="root_1",
            content="Record 42.",
            started_at=started_at,
        ),
    )
    history = await rebuild(conversation.id)

    async with _scripted_provider([_ScriptedResponse("resp_1", [_message_item("Still 42.")])], monkeypatch) as requests:
        events, _context = await _run_turn(
            model=OPENAI_MODEL,
            user_input="Which record?",
            prior_history=[message for message in history if message["role"] != "system"],
            custom_metrics={},
            processing_tenant=processing_tenant,
            funded_processing_tenant=funded_processing_tenant,
            monkeypatch=monkeypatch,
            tool_name=tool_name,
        )

    assert _errors(events) == []
    [request] = requests
    [advertised] = [tool["name"] for tool in request["tools"] if tool["type"] == "function"]
    assert advertised != tool_name
    [call] = [item for item in request["input"] if item.get("type") == "function_call"]
    assert (call["call_id"], call["name"]) == ("call_lookup", advertised)
    [output] = [item for item in request["input"] if item.get("type") == "function_call_output"]
    assert (output["call_id"], json.loads(output["output"])) == ("call_lookup", {"record": 42})
    [stored] = [call for message in history for call in message.get("tool_calls") or []]
    assert stored["function"]["name"] == tool_name
