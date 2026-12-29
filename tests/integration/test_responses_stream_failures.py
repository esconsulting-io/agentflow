"""Real LiteLLM Responses streams against a local provider: stream failures and the single open-retry owner."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
import json
import logging
import os
import time

from aiohttp import web
import pytest

from agentflow_core.agents._models import RuntimeContextInvariants, TurnState, _RunState
from agentflow_core.agents.agent import Agent
from agentflow_core.context.message_roles import MessageRole
from agentflow_core.context.tool_context import clear_context
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.llm.counter_redis import close_llm_counter_redis
from agentflow_core.llm.litellm_service import LiteLLMService
from agentflow_core.models.call_overrides import LLMCallOverrides
from agentflow_core.models.executable import EventType, ExecutionContext
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
from agentflow_core.utils.async_tasks import drain_background_tasks
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.fixtures.tenant_model_policy import clear_default_council_models

pytestmark = [pytest.mark.integration, pytest.mark.database]

MODEL = "openai/gpt-5.4-mini"
USER_ID = "auth0|responses-stream-failures-test"
TEST_REDIS_URL = os.getenv("PROVIDER_ACCOUNTING_TEST_REDIS_URL", "redis://127.0.0.1:6379/15")
LOOKUP_TOOL = {
    "type": "function",
    "function": {
        "name": "lookup_record",
        "description": "Look up a record",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
}

USER_INPUT = "Answer the question."

# A provider message that must never reach the user: providers put account and key ids in it.
RAW_PROVIDER_MESSAGE = "Tokens per Minute exceeded for key xai-test-key-fragment: 73051/50000"

Attempt = Callable[[web.Request], Awaitable[web.StreamResponse]]
SSEBody = Callable[[web.StreamResponse], Awaitable[None]]


def _response(status: str, *, output: list[dict] | None = None) -> dict:
    response = {
        "id": "resp_eof_retry",
        "object": "response",
        "created_at": 1_790_000_000,
        "model": "gpt-5.4-mini",
        "status": status,
        "output": output or [],
    }
    if status == "completed":
        response["usage"] = {
            "input_tokens": 12,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 3,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 15,
        }
    return response


async def _send(stream: web.StreamResponse, event: dict) -> None:
    await stream.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())


async def _created(stream: web.StreamResponse) -> None:
    await _send(stream, {"type": "response.created", "sequence_number": 0, "response": _response("in_progress")})


async def _eof_before_output(stream: web.StreamResponse) -> None:
    await _created(stream)


async def _eof_after_text(stream: web.StreamResponse) -> None:
    await _created(stream)
    await _send(
        stream,
        {
            "type": "response.output_item.added",
            "sequence_number": 1,
            "output_index": 0,
            "item": {
                "type": "message",
                "id": "msg_partial",
                "role": "assistant",
                "status": "in_progress",
                "content": [],
            },
        },
    )
    await _send(
        stream,
        {
            "type": "response.output_text.delta",
            "sequence_number": 2,
            "item_id": "msg_partial",
            "output_index": 0,
            "content_index": 0,
            "delta": "Partial answer that reached the client.",
        },
    )


async def _stall_after_created(stream: web.StreamResponse) -> None:
    await _created(stream)
    await asyncio.Event().wait()


async def _completed_text(stream: web.StreamResponse) -> None:
    text = "Recovered answer."
    message = {
        "type": "message",
        "id": "msg_done",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }
    await _created(stream)
    await _send(
        stream,
        {
            "type": "response.output_item.added",
            "sequence_number": 1,
            "output_index": 0,
            "item": {**message, "status": "in_progress", "content": []},
        },
    )
    await _send(
        stream,
        {
            "type": "response.output_text.delta",
            "sequence_number": 2,
            "item_id": "msg_done",
            "output_index": 0,
            "content_index": 0,
            "delta": text,
        },
    )
    await _send(
        stream,
        {"type": "response.output_item.done", "sequence_number": 3, "output_index": 0, "item": message},
    )
    await _send(
        stream,
        {"type": "response.completed", "sequence_number": 4, "response": _response("completed", output=[message])},
    )


def _sse(body: SSEBody) -> Attempt:
    async def attempt(request: web.Request) -> web.StreamResponse:
        stream = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await stream.prepare(request)
        await body(stream)
        return stream

    return attempt


def _rate_limited(headers: dict[str, str]) -> Attempt:
    async def attempt(_request: web.Request) -> web.StreamResponse:
        return web.json_response(
            {"error": {"message": RAW_PROVIDER_MESSAGE, "type": "rate_limit_exceeded", "code": "rate_limit_exceeded"}},
            status=429,
            headers=headers,
        )

    return attempt


@asynccontextmanager
async def _fake_responses_provider(attempts: list[Attempt], monkeypatch) -> AsyncIterator[list[dict]]:
    """Serve one scripted response per POST /v1/responses and record each request body."""
    requests: list[dict] = []
    scripted = list(attempts)

    async def handle(request: web.Request) -> web.StreamResponse:
        requests.append(await request.json())
        if not scripted:
            raise web.HTTPInternalServerError(text="unexpected extra provider attempt")
        return await scripted.pop(0)(request)

    app = web.Application()
    app.router.add_post("/v1/responses", handle)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{port}/v1")
    try:
        yield requests
    finally:
        await runner.cleanup()


async def _run_agent(*, processing_tenant: str, funded_processing_tenant, monkeypatch) -> list:
    await clear_default_council_models(processing_tenant)
    await get_tenant_llm_service().set_model_availability(
        processing_tenant,
        disabled_providers=[],
        enabled_models=[MODEL],
        updated_by=canonical_test_user_id(USER_ID),
    )
    await close_llm_counter_redis()
    monkeypatch.setenv("REDIS_URL", TEST_REDIS_URL)
    monkeypatch.setattr("agentflow_core.llm.counter_redis.REDIS_URL", TEST_REDIS_URL)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-responses-eof")

    agent = Agent(
        name="ResponsesEOFAgent",
        llm_service=LiteLLMService(),
        llm_config={"model": MODEL},
        max_turns=3,
    )

    async def _prepare_run(**kwargs):  # noqa: ANN003
        context: ExecutionContext = kwargs["context"]
        context.conversation_history.append({"role": MessageRole.USER, "content": kwargs["input"]})
        return _RunState(
            request_context=RuntimeContext(memory_enabled=True, agent_invocation_mode=AgentInvocationMode.DIRECT),
            executor=None,  # type: ignore[arg-type]  # the scripted provider never calls a tool
            params=LLMCallOverrides(),
            system_messages=[],
            tools=[LOOKUP_TOOL],
            injection_invariants=RuntimeContextInvariants(),
            max_turns=3,
            turn_state=TurnState(),
            llmobs_handle=None,
            execution_start=time.perf_counter(),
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
        events = [event async for event in agent.run(USER_INPUT, stream=True, verbose=True, call_id="stream_failure")]
        await drain_background_tasks(timeout=5.0)
    finally:
        clear_context()
        await close_llm_counter_redis()
    return events


def _final_text(events: list) -> str:
    return "".join(
        event.content for event in events if event.type == EventType.DELTA and isinstance(event.content, str)
    )


def _errors(events: list) -> list:
    return [event for event in events if event.type == EventType.ERROR]


async def test_eof_before_any_output_fails_the_turn_without_reopening(
    processing_tenant, funded_processing_tenant, monkeypatch
):
    async with _fake_responses_provider([_sse(_eof_before_output), _sse(_completed_text)], monkeypatch) as requests:
        events = await _run_agent(
            processing_tenant=processing_tenant,
            funded_processing_tenant=funded_processing_tenant,
            monkeypatch=monkeypatch,
        )

    assert len(requests) == 1
    assert _final_text(events) == ""
    assert _errors(events)[-1].content["error_type"] == "ProviderAcceptedStreamError"


async def test_eof_after_visible_output_keeps_the_partial_and_fails(
    processing_tenant, funded_processing_tenant, monkeypatch
):
    async with _fake_responses_provider([_sse(_eof_after_text)], monkeypatch) as requests:
        events = await _run_agent(
            processing_tenant=processing_tenant,
            funded_processing_tenant=funded_processing_tenant,
            monkeypatch=monkeypatch,
        )

    assert len(requests) == 1
    assert _final_text(events) == "Partial answer that reached the client."
    assert _errors(events)[-1].content["error_type"] == "ProviderAcceptedStreamError"


async def test_stall_after_response_created_fails_with_first_chunk_timeout(
    processing_tenant, funded_processing_tenant, monkeypatch
):
    monkeypatch.setattr("agentflow_core.config.settings.LLM_STREAM_FIRST_CHUNK_TIMEOUT", 0.5)
    async with _fake_responses_provider([_sse(_stall_after_created), _sse(_completed_text)], monkeypatch) as requests:
        events = await _run_agent(
            processing_tenant=processing_tenant,
            funded_processing_tenant=funded_processing_tenant,
            monkeypatch=monkeypatch,
        )

    assert len(requests) == 1
    assert _errors(events)[-1].content["error_type"] == "StreamIdleTimeout"
    assert _errors(events)[-1].content["error_category"] == "provider_timeout"


async def test_rate_limit_waits_the_provider_retry_after_then_succeeds(
    processing_tenant, funded_processing_tenant, monkeypatch
):
    # Without the provider's 50 ms wait the jittered backoff would sleep at least this long.
    monkeypatch.setattr("agentflow_core.config.settings.LLM_STREAM_RETRY_BASE_DELAY", 20.0)
    async with _fake_responses_provider(
        [_rate_limited({"retry-after-ms": "50"}), _sse(_completed_text)], monkeypatch
    ) as requests:
        started = time.perf_counter()
        events = await _run_agent(
            processing_tenant=processing_tenant,
            funded_processing_tenant=funded_processing_tenant,
            monkeypatch=monkeypatch,
        )
        elapsed = time.perf_counter() - started

    assert len(requests) == 2
    assert elapsed < 20.0
    assert _errors(events) == []
    assert _final_text(events) == "Recovered answer."


async def test_rate_limit_longer_than_the_retry_budget_fails_once_with_a_typed_error(
    processing_tenant, funded_processing_tenant, monkeypatch, caplog
):
    caplog.set_level(logging.WARNING)
    async with _fake_responses_provider(
        [_rate_limited({"retry-after": "120"}), _sse(_completed_text)], monkeypatch
    ) as requests:
        events = await _run_agent(
            processing_tenant=processing_tenant,
            funded_processing_tenant=funded_processing_tenant,
            monkeypatch=monkeypatch,
        )

    assert len(requests) == 1
    error = _errors(events)[-1].content
    assert error["error_type"] == "RateLimitError"
    assert error["error_category"] == "provider_rate_limit"
    assert error["retryable"] is True
    assert error["retry_after_seconds"] == 120
    assert error["error_message"] == "The model provider is rate limiting requests. Try again in about 120 seconds."
    assert all("xai-test-key-fragment" not in json.dumps(event.content, default=str) for event in events)
    exhausted = [
        record for record in caplog.records if getattr(record, "event", None) == "llm.stream_open_retry_exhausted"
    ]
    assert len(exhausted) == 1
    assert exhausted[0].data["owner"] == "agent"
    assert exhausted[0].data["attempts"] == 1
    assert exhausted[0].levelno == logging.WARNING
    assert "xai-test-key-fragment" not in exhausted[0].getMessage()


async def test_connection_loss_after_response_created_never_reopens_generation(
    processing_tenant, funded_processing_tenant, monkeypatch
):
    async def disconnected(request: web.Request) -> web.StreamResponse:
        stream = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await stream.prepare(request)
        await _created(stream)
        await asyncio.sleep(0.01)
        assert request.transport is not None
        request.transport.abort()
        return stream

    async with _fake_responses_provider([disconnected, _sse(_completed_text)], monkeypatch) as requests:
        events = await _run_agent(
            processing_tenant=processing_tenant,
            funded_processing_tenant=funded_processing_tenant,
            monkeypatch=monkeypatch,
        )
    assert len(requests) == 1
    assert _final_text(events) == ""
    assert _errors(events)[-1].content["error_type"] == "ProviderAcceptedStreamError"


async def test_failed_response_after_acceptance_keeps_charge_uncertain_without_retry(
    processing_tenant, funded_processing_tenant, monkeypatch, caplog
):
    async def blocked(stream: web.StreamResponse) -> None:
        await _created(stream)
        response = _response("failed")
        response["error"] = {"type": "invalid_request_error", "code": "invalid_response", "message": "Request blocked."}
        await _send(stream, {"type": "response.failed", "sequence_number": 1, "response": response})

    async with _fake_responses_provider([_sse(blocked), _sse(_completed_text)], monkeypatch) as requests:
        events = await _run_agent(
            processing_tenant=processing_tenant,
            funded_processing_tenant=funded_processing_tenant,
            monkeypatch=monkeypatch,
        )
    assert len(requests) == 1
    assert not _final_text(events)
    error = _errors(events)[-1].content
    assert any("invalid_response" in record.getMessage() for record in caplog.records)
    assert error["error_type"] == "ProviderStreamGenerationError"
    assert error["error_category"] == "charge_unknown"
    assert error["retryable"] is False
