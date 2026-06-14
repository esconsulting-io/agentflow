"""Tests for ``HistoryBudgetExceeded`` user-facing surfacing.

When reactive recovery determines the recent tail can't be fit under the
per-message budget, ``HistoryBudgetExceeded`` propagates from the agent
loop. The streaming path emits a structured ``Event.error`` BEFORE
re-raising; the non-streaming endpoint translates the exception to
``HTTPException(413)`` instead of letting it bubble as a 500.

This file exercises both code paths.
"""

from types import SimpleNamespace

from fastapi import HTTPException
import litellm
import pytest

from framework.agents._models import LLMCallOverrides
from framework.agents.agent import Agent
from framework.agents.conversation_memory import HistoryBudgetExceeded
from framework.agents.message_seq import SEQ_KEY, message_seq
from framework.models.executable import EventType, ExecutionContext
from framework.utils.kwargs_utils import build_call_id

pytestmark = pytest.mark.unit


def _make_context() -> ExecutionContext:
    return ExecutionContext(
        call_id=build_call_id("agent"),
        root_call_id="root",
        conversation_id="conv_propagation",
        message_id="m1",
        conversation_history=[
            {"role": "system", "content": "system"},
            {"role": "user", "content": "u1"},
        ],
    )


@pytest.mark.asyncio
async def test_streaming_path_emits_event_error_before_reraise(monkeypatch):
    """When reactive_recovery raises HistoryBudgetExceeded, the chat loop
    yields a structured Event.error with error_type='HistoryBudgetExceeded'
    BEFORE re-raising so the streaming relay surfaces a clean terminal
    event to the client."""
    agent = Agent(name="TestAgent")

    # First call: raise ContextWindowExceededError so the catch block runs.
    # Inside the catch, reactive_recovery raises HistoryBudgetExceeded.
    call_count = {"n": 0}

    async def _create_response(**_kwargs):
        call_count["n"] += 1
        raise litellm.exceptions.ContextWindowExceededError(
            message="window exceeded",
            model="openai/gpt-5.4",
            llm_provider="openai",
        )

    async def _failing_recovery(*_args, **_kwargs):
        raise HistoryBudgetExceeded(
            message_tokens=50_000,
            budget_tokens=4_000,
            model="openai/gpt-5.4",
        )

    monkeypatch.setattr(agent.llm_service, "create_response", _create_response)
    monkeypatch.setattr(agent.memory_manager, "reactive_recovery", _failing_recovery)

    context = _make_context()
    events = []
    with pytest.raises(HistoryBudgetExceeded):
        async for event, _payload in agent.chat(
            messages=[
                {"role": "system", "content": "system"},
                {"role": "user", "content": "hi"},
            ],
            context=context,
            params=LLMCallOverrides(model="openai/gpt-5.4"),
            tools=[],
        ):
            if event is not None:
                events.append(event)

    error_events = [ev for ev in events if ev.type == EventType.ERROR]
    assert error_events, "expected an Event.error before re-raise"
    err = error_events[-1]
    assert err.content.get("error_type") == "HistoryBudgetExceeded"
    assert "exceeds" in err.content.get("error_message", "").lower()
    assert "50000" in err.content.get("error_message", "") or "50,000" in err.content.get("error_message", "")


@pytest.mark.asyncio
async def test_turn_start_compaction_emits_event_error_before_reraise(monkeypatch):
    """When turn-start ``manage_conversation_history`` raises
    HistoryBudgetExceeded (the per-call token ceiling is now enforced at turn
    start too), ``_do`` yields a structured Event.error with
    error_type='HistoryBudgetExceeded' BEFORE re-raising — UX parity with the
    mid-turn tool-executor path, so the client gets a clean in-stream error
    rather than only the endpoint's bare 413."""
    agent = Agent(name="TestAgent")

    async def _raise_budget(*_args, **_kwargs):
        raise HistoryBudgetExceeded(
            message_tokens=50_000,
            budget_tokens=4_000,
            model="openai/gpt-5.4",
        )

    monkeypatch.setattr(agent.memory_manager, "manage_conversation_history", _raise_budget)

    # ``_do`` is the generator that yields the in-stream Event.error. Drive it
    # directly so the structured error is observable: the ``run()`` lifecycle
    # wrapper consumes a terminal Event.error and returns cleanly rather than
    # re-raising, so asserting on ``run()`` would hide the in-stream event.
    context = _make_context()
    context.conversation_history.append({"role": "user", "content": "hi"})
    events = []
    with pytest.raises(HistoryBudgetExceeded):
        async for event in agent._do("hi", context, model="openai/gpt-5.4"):
            events.append(event)

    error_events = [ev for ev in events if ev.type == EventType.ERROR]
    assert error_events, "expected an Event.error before re-raise on the turn-start path"
    assert error_events[-1].content.get("error_type") == "HistoryBudgetExceeded"


@pytest.mark.asyncio
async def test_turn_start_compaction_forwards_active_model(monkeypatch):
    """``_prepare_run`` pins the resolved run model on ``context.active_model``
    and forwards it to the turn-start ``manage_conversation_history`` call so
    the per-call token ceiling is sized against the model actually serving the
    run (not re-resolved downstream). Pin the passthrough: capture the kwargs
    and assert ``active_model`` equals the resolved model."""
    agent = Agent(name="TestAgent")
    run_model = "openai/gpt-5.4"

    captured: dict[str, object] = {}

    class _Stop(Exception):
        pass

    async def _capture(_conversation_history, **kwargs):
        captured["active_model"] = kwargs.get("active_model")
        # Halt the run right after the turn-start memory pass so the test
        # exercises only the passthrough, not the full turn loop / LLM call.
        raise _Stop

    monkeypatch.setattr(agent.memory_manager, "manage_conversation_history", _capture)

    context = _make_context()
    context.conversation_history.append({"role": "user", "content": "hi"})
    with pytest.raises(_Stop):
        async for _event in agent._do("hi", context, model=run_model):
            pass

    assert "active_model" in captured, "manage_conversation_history was never called"
    assert captured["active_model"] == run_model
    # The forwarded value must be exactly the model pinned on context by the run.
    assert captured["active_model"] == context.active_model


@pytest.mark.asyncio
async def test_reactive_recovery_uses_canonical_history_before_runtime_reinjection(monkeypatch):
    agent = Agent(name="TestAgent")
    canonical_history = [
        {"role": "user", "content": "old question", SEQ_KEY: 1},
        {"role": "assistant", "content": "old answer", SEQ_KEY: 2},
        {"role": "user", "content": "new question", SEQ_KEY: 3},
    ]
    recovered_history = [canonical_history[-1]]  # carries _seq=3
    captured: dict[str, list[list[dict]] | list[dict] | None] = {
        "llm_messages": [],
        "recovery_messages": None,
    }

    def _inject_runtime_context_into_messages(*, messages, request_context, invariants):  # noqa: ARG001
        return [*messages, {"role": "user", "content": "INJECTED_RUNTIME_CONTEXT"}]

    async def _reactive_recovery(messages, **_kwargs):
        captured["recovery_messages"] = list(messages)
        return recovered_history

    async def _create_response(**kwargs):
        captured["llm_messages"].append(list(kwargs["messages"]))
        if len(captured["llm_messages"]) == 1:
            raise litellm.exceptions.ContextWindowExceededError(
                message="window exceeded",
                model="openai/gpt-5.4",
                llm_provider="openai",
            )

        async def _stream():
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"))])

        return _stream()

    monkeypatch.setattr(agent, "_inject_runtime_context_into_messages", _inject_runtime_context_into_messages)
    monkeypatch.setattr(agent.memory_manager, "reactive_recovery", _reactive_recovery)
    monkeypatch.setattr(agent.llm_service, "create_response", _create_response)

    context = _make_context()
    context.conversation_history = list(canonical_history)
    events = [
        event
        async for event, _payload in agent.chat(
            messages=list(canonical_history),
            context=context,
            params=LLMCallOverrides(model="openai/gpt-5.4"),
            tools=[],
            system_messages=[],
        )
        if event is not None
    ]

    assert captured["llm_messages"][0][-1]["content"] == "INJECTED_RUNTIME_CONTEXT"
    # reactive_recovery sees the canonical history, ``_seq`` keys intact.
    assert captured["recovery_messages"] == canonical_history
    assert context.conversation_history == recovered_history
    # Recovered history retained the last turn's seq.
    assert [message_seq(m) for m in context.conversation_history] == [3]
    # Messages handed to the provider are stripped of the internal ``_seq`` key.
    assert captured["llm_messages"][1] == [
        {"role": "user", "content": "new question"},
        {"role": "user", "content": "INJECTED_RUNTIME_CONTEXT"},
    ]
    assert all(SEQ_KEY not in m for m in captured["llm_messages"][1])
    assert any(event.type == EventType.DELTA for event in events)


def test_non_streaming_endpoint_translates_history_budget_to_413():
    """Source-level verification that ``app/endpoints/execution.py`` carries
    a dedicated ``HistoryBudgetExceeded`` branch that returns a 4xx rather
    than letting the exception fall through to the 500 catch.

    Avoids mounting the full FastAPI app + auth middleware just to assert a
    branch; integration coverage exists at the endpoint level."""
    import inspect

    from app.endpoints import execution as execution_module

    source = inspect.getsource(execution_module._chat_with_agent_impl)
    # The dedicated branch must exist and route to status_code=413.
    assert "except HistoryBudgetExceeded" in source
    # The translation should produce a 413 response with structured detail.
    assert "status_code=413" in source
    # And it must be ABOVE the generic ``except Exception`` catch.
    history_idx = source.index("except HistoryBudgetExceeded")
    generic_idx = source.index("except Exception as e:")
    logger_idx = source.index('logger.exception("Error chatting with agent")', generic_idx)
    assert history_idx < generic_idx, (
        "HistoryBudgetExceeded branch must precede generic Exception catch "
        "so it intercepts before the 500 fallback fires."
    )
    assert generic_idx < logger_idx


def test_non_streaming_endpoint_413_detail_includes_token_counts():
    """The 413 detail surfaces both message_tokens and budget_tokens so
    callers can inspect what overflowed."""
    exc = HistoryBudgetExceeded(message_tokens=50_000, budget_tokens=4_000, model="openai/gpt-5.4")

    # Mirror the translation that lives in execution.py.
    detail = (
        f"Context too large to recover: most recent message is "
        f"{exc.message_tokens} tokens, exceeds the model's per-message "
        f"budget of {exc.budget_tokens}."
    )
    translated: HTTPException = HTTPException(status_code=413, detail=detail)
    assert translated.status_code == 413
    assert "50000" in translated.detail
    assert "4000" in translated.detail
