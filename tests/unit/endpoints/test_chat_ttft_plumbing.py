"""The request-receipt stamp must reach the run, or TTFT silently reads zero.

``Executable.run`` pops ``request_started_at`` out of ``**kwargs`` with a
``None`` default, so a renamed or dropped kwarg anywhere along the chat dispatch
chain does not raise — it just stops recording end-to-end TTFT forever, and the
only symptom is a metric that quietly never appears. These tests pin both ends
of that chain.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.requests import Request

from agentflow_core.app.agent_start_service import BaseAgentRequest
from agentflow_core.app.compare_variant_turns import build_chat_variant_run
from agentflow_core.app.endpoints.execution import chat_with_agent
from agentflow_core.app.middleware.tracing_middleware import REQUEST_RECEIVED_AT_SCOPE_KEY
from agentflow_core.models.executable import ExecutionContext, SeqBlockExhausted


def test_chat_variant_run_preserves_owned_sequence_end_and_request_receipt_stamp():
    captured: dict = {}

    class _FakeAgent:
        def run(self, **kwargs):
            captured.update(kwargs)
            return iter(())

    prepared_run = SimpleNamespace(
        agent_input="hello",
        conversation_history=[],
        user_turn_started_at=None,
    )

    build_chat_variant_run(
        agent=_FakeAgent(),
        request=SimpleNamespace(verbose=False, message="hello"),
        prepared_run=prepared_run,
        conversation_id="conv_1",
        message_id="msg_1",
        persist_trace_phases=False,
        request_started_at=1234.5,
        guardrail_execution_plan=None,
        conversation_run_id=None,
        variant_root_call_id="call_1",
        variant_initial_seq=1,
        variant_seq_block_end=4,
        variant_request_context=SimpleNamespace(),
        variant_kwargs={},
    )

    assert captured["request_started_at"] == 1234.5
    context = ExecutionContext(
        call_id=captured["call_id"],
        initial_seq=captured["initial_seq"],
        seq_block_end=captured.get("seq_block_end"),
    )
    assert [context.next_seq() for _ in range(3)] == [1, 2, 3]
    with pytest.raises(SeqBlockExhausted):
        context.next_seq()


@pytest.mark.asyncio
async def test_http_chat_route_forwards_the_middleware_receipt_stamp(monkeypatch):
    captured: dict = {}

    async def capture_impl(**kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr("agentflow_core.app.agent_chat_execution.execute_agent_chat", capture_impl)
    request = BaseAgentRequest(message="hello", message_id="message_1")
    principal = SimpleNamespace(tenant_name="tenant", user_id="user")
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/agents/a/chat",
        "headers": [],
        REQUEST_RECEIVED_AT_SCOPE_KEY: 1234.5,
    }

    result = await chat_with_agent(
        request=request,
        http_request=Request(scope),
        id="agent_1",
        current_user=principal,
        credentials=None,
    )

    assert result == {"ok": True}
    assert captured["request_started_at"] == 1234.5


@pytest.mark.asyncio
async def test_run_rejects_a_non_float_request_stamp():
    """A stray string would make every TTFT subtraction blow up mid-stream,
    long after the bad value was introduced. Fail at the boundary instead."""
    from agentflow_core.execution.executable import Executable
    from agentflow_core.execution_contract import ExecutionType

    class _Noop(Executable):
        _role = ExecutionType.AGENT

        async def _do(self, input, context, **kwargs):  # noqa: A002 — base signature
            return
            yield  # pragma: no cover — makes ``_do`` an async generator

    runner = _Noop(name="noop")

    with pytest.raises(ValueError, match="request_started_at"):
        async for _ in runner.run(input="hi", request_started_at="not-a-float"):
            pass


def test_execution_context_defaults_the_request_stamp_to_none():
    """Sub-agent and worker runs have no waiting user; TTFT must stay absent."""
    context = ExecutionContext(call_id="call_sub")

    assert context.request_started_at is None
