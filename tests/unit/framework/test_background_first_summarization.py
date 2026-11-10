"""Unit tests for the cold-start background summarization path.

These guard the TTFT optimisation that defers the *first* summarization of
a conversation to a background task. The existing behaviour (synchronous
cold-start) is preserved when ``allow_background_cold_start=False`` — which
remains the default unless a caller explicitly opts into the rollout.
"""

import asyncio
from contextlib import contextmanager
import time
import types
from unittest.mock import AsyncMock
import uuid

import pytest

from framework.agents._models import ChatTurnResult
from framework.agents.conversation_memory import (
    HISTORY_GAP_RETRIEVAL_DIRECTIVE,
    ConversationMemoryManager,
    MemoryConfig,
)
from framework.agents.message_seq import SEQ_KEY
from framework.services.conversation_service import ConversationService
from tests.fixtures.root_memory_checkpoint import install_root_checkpoint_boundary

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _summary_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """History summaries resolve their model through the tenant waterfall; these tests pin its result."""
    monkeypatch.setattr(
        ConversationMemoryManager,
        "_resolve_summary_model",
        staticmethod(AsyncMock(return_value="openai/gpt-5.4")),
    )


class _FakeLLMService:
    """Records every summarization prompt and its usage-attribution context."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.contexts: list[object] = []
        self.resolved_agent_ids: list[str | None] = []
        self.resolved_agent_names: list[str | None] = []

    async def create_chat_completion(
        self,
        *,
        messages,
        model,  # noqa: ARG002
        stream,  # noqa: ARG002
        max_tokens,  # noqa: ARG002
        reasoning=None,  # noqa: ARG002
        context=None,
    ):
        from framework.llm.litellm_service import _resolve_usage_agent_id, _resolve_usage_agent_name

        prompt = messages[0]["content"]
        self.prompts.append(prompt)
        self.contexts.append(context)
        self.resolved_agent_ids.append(_resolve_usage_agent_id(context))
        self.resolved_agent_names.append(_resolve_usage_agent_name(context))
        summary_text = f"summary-{len(self.prompts)}"
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=summary_text))]
        )


def _history(*pairs: tuple[str, str]) -> list[dict]:
    result: list[dict] = [{"role": "system", "content": "system prompt"}]
    for role, content in pairs:
        result.append({"role": role, "content": content})
    return result


def _stamp_seqs(history: list[dict]) -> list[dict]:
    counter = 0
    for msg in history:
        if msg.get("role") == "system":
            msg.pop(SEQ_KEY, None)
        else:
            counter += 1
            msg[SEQ_KEY] = counter
    return history


def _assert_conversation_summary_event(message: dict) -> None:
    role = getattr(message.get("role"), "value", message.get("role"))
    assert role == "user"
    assert "<system_events>" in message["content"]
    assert "<conversation_summary>" in message["content"]


def _assert_history_gap_notice(content: str) -> None:
    assert HISTORY_GAP_RETRIEVAL_DIRECTIVE in content


def _install_checkpoint_store(monkeypatch) -> dict[str, dict]:
    store: dict[str, dict] = {}

    async def _get_checkpoint(conversation_id: str):
        return store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        current = store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        store[conversation_id] = checkpoint
        return True

    async def _noop_update(conversation_id: str, **kwargs):  # noqa: ARG001
        return None

    async def _noop_add_event_part(**kwargs):  # noqa: ARG001
        return None

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))
    monkeypatch.setattr(ConversationService, "update_conversation", staticmethod(_noop_update))
    monkeypatch.setattr(ConversationService, "add_system_event_part", staticmethod(_noop_add_event_part))
    return store


@contextmanager
def _bound_test_root(conversation_id: str, root_call_id: str):
    from framework.services.conversation_root_turn_service import (
        RootTurnAuthority,
        RootTurnLease,
        bind_root_turn,
    )

    lease = RootTurnLease(
        authority=RootTurnAuthority(conversation_id, uuid.uuid4(), 1, "test-attempt", "test-tenant"),
        valid_until=time.monotonic() + 60,
        run_id=f"run-{conversation_id}",
        root_call_id=root_call_id,
    )
    with bind_root_turn(lease):
        yield
    lease.released = True


def _install_fire_and_forget_probe(monkeypatch, scheduled: list[str]) -> None:
    def _probe(coro, *, description: str, on_error=None):  # noqa: ANN001
        scheduled.append(description)
        return asyncio.create_task(coro)

    monkeypatch.setattr("framework.agents.conversation_memory.fire_and_forget", _probe)


def _build_manager() -> tuple[ConversationMemoryManager, _FakeLLMService]:
    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
        ),
        llm_service=llm,
    )
    return manager, llm


def _long_history() -> list[dict]:
    return _history(
        ("user", "u1"),
        ("assistant", "a1"),
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
    )


async def _fake_process_chat_turn(self, context, **_kwargs):  # noqa: ANN001
    yield (
        None,
        ChatTurnResult(
            content="Final answer.",
            tool_calls=[],
            reasoning="",
            content_start_seq=1,
            reasoning_start_seq=None,
        ),
    )


@pytest.mark.asyncio
async def test_cold_start_background_returns_notice_without_blocking(monkeypatch):
    """When opt-in flag is set, cold-start summarization is deferred."""
    store = _install_checkpoint_store(monkeypatch)
    install_root_checkpoint_boundary(monkeypatch, store)
    scheduled: list[str] = []
    _install_fire_and_forget_probe(monkeypatch, scheduled)
    manager, llm = _build_manager()

    history = _long_history()
    with _bound_test_root("conv_cold_bg", "root-conv-cold-bg"):
        pruned = await manager.manage_conversation_history(
            _stamp_seqs(history),
            conversation_id="conv_cold_bg",
            summarize_even_if_under_limit=True,
            allow_background_cold_start=True,
            root_call_id="root-conv-cold-bg",
        )

    # The synchronous call does NOT summarize — no LLM prompt yet.
    assert llm.prompts == []

    # Returned history is system + cold-start notice + recent tail.
    assert len(pruned) == 4
    assert pruned[0]["content"] == "system prompt"
    assert "temporarily outside this turn's context" in pruned[1]["content"]
    assert "while they are summarized in the background" in pruned[1]["content"]
    assert "The summary will be available for the next turn" in pruned[1]["content"]
    _assert_history_gap_notice(pruned[1]["content"])
    assert pruned[2]["content"] == "a2"
    assert pruned[3]["content"] == "u3"

    # Background task runs on its own; wait for both the LLM prompt AND
    # the subsequent checkpoint write to land. The previous loop only
    # waited for `llm.prompts` to populate, but `compare_and_set` is
    # awaited *after* the LLM call returns — under CI contention the
    # store assertion below would race the event loop and intermittently
    # see an empty dict.
    for _ in range(40):
        if llm.prompts and "conv_cold_bg" in store:
            break
        await asyncio.sleep(0.05)
    assert len(llm.prompts) == 1
    assert scheduled == ["background conversation summarization"]
    assert "conv_cold_bg" in store
    assert store["conv_cold_bg"]["covered_until_seq"] > 0


@pytest.mark.asyncio
async def test_cold_start_background_opt_out_stays_synchronous(monkeypatch):
    """Default flag preserves the old synchronous behaviour."""
    _install_checkpoint_store(monkeypatch)
    scheduled: list[str] = []
    _install_fire_and_forget_probe(monkeypatch, scheduled)
    manager, llm = _build_manager()

    history = _long_history()
    pruned = await manager.manage_conversation_history(
        _stamp_seqs(history),
        conversation_id="conv_sync_default",
        summarize_even_if_under_limit=True,
        # allow_background_cold_start defaults to False
    )

    assert len(llm.prompts) == 1
    assert scheduled == []
    _assert_conversation_summary_event(pruned[1])


@pytest.mark.asyncio
async def test_cold_start_background_noop_without_seqs(monkeypatch):
    """Without any message ``_seq``, can_persist is False so the background path cannot run."""
    _install_checkpoint_store(monkeypatch)
    manager, llm = _build_manager()

    history = _long_history()  # unstamped — no durable seqs
    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_no_seq",
        summarize_even_if_under_limit=True,
        allow_background_cold_start=True,
    )

    # Fell through to the synchronous path — LLM fired.
    assert len(llm.prompts) == 1
    _assert_conversation_summary_event(pruned[1])


@pytest.mark.asyncio
async def test_cold_start_background_noop_when_force_refresh(monkeypatch):
    """force_refresh_summary=True bypasses the deferred path."""
    _install_checkpoint_store(monkeypatch)
    manager, llm = _build_manager()

    history = _long_history()
    pruned = await manager.manage_conversation_history(
        _stamp_seqs(history),
        conversation_id="conv_force",
        allow_background_cold_start=True,
        force_refresh_summary=True,
    )

    assert len(llm.prompts) == 1
    _assert_conversation_summary_event(pruned[1])


@pytest.mark.asyncio
async def test_background_summarize_uses_copied_contextvars_and_conversation_context(monkeypatch):
    """The created task keeps the request contextvars it needs, while the
    explicit usage context carries only the conversation for rollup recovery."""
    from framework.context.tool_context import clear_context, set_agent_id, set_agent_name

    store = _install_checkpoint_store(monkeypatch)
    install_root_checkpoint_boundary(monkeypatch, store)
    manager, llm = _build_manager()
    history = _long_history()

    agent_id = "8f9e0d1c-2b3a-4c5d-9e6f-7a8b9c0d1e2f"
    set_agent_id(agent_id)
    set_agent_name("RecordsTable")
    try:
        with _bound_test_root("conv_bg_attribution", "root-bg-attribution"):
            await manager.manage_conversation_history(
                _stamp_seqs(history),
                conversation_id="conv_bg_attribution",
                summarize_even_if_under_limit=True,
                allow_background_cold_start=True,
                root_call_id="root-bg-attribution",
            )
    finally:
        # Request teardown: agent contextvars are gone before the
        # background task's LLM call runs.
        clear_context()

    for _ in range(40):
        if llm.contexts and "conv_bg_attribution" in store:
            break
        await asyncio.sleep(0.05)
    assert len(llm.contexts) == 1

    ctx = llm.contexts[0]
    assert ctx is not None
    assert ctx.conversation_id == "conv_bg_attribution"
    assert ctx.agent_id is None
    assert ctx.agent_name is None
    # The recorder resolves copied task contextvars at LLM-call time. The
    # parent test task's later ``clear_context`` does not erase the child task's
    # context snapshot.
    assert llm.resolved_agent_ids == [agent_id]
    assert llm.resolved_agent_names == ["RecordsTable"]


@pytest.mark.asyncio
async def test_background_summarize_completion_is_logged(monkeypatch):
    store = _install_checkpoint_store(monkeypatch)
    install_root_checkpoint_boundary(monkeypatch, store)
    manager, llm = _build_manager()
    logs: list[tuple[str, dict[str, object] | None]] = []

    def _info(message: str, data: dict[str, object] | None = None) -> None:
        logs.append((message, data))

    monkeypatch.setattr("framework.agents.conversation_memory.logger.info", _info)

    history = _long_history()
    with _bound_test_root("conv_bg_observable", "root_bg_observable"):
        await manager.manage_conversation_history(
            _stamp_seqs(history),
            conversation_id="conv_bg_observable",
            summarize_even_if_under_limit=True,
            allow_background_cold_start=True,
            root_call_id="root_bg_observable",
            trigger_reason="context_usage_threshold",
        )

    completed: dict[str, object] | None = None
    checkpoint: dict[str, object] | None = None
    for _ in range(40):
        checkpoint = store.get("conv_bg_observable")
        completed = next(
            (
                data
                for message, data in logs
                if message == "Background summarization completed"
                and data is not None
                and data.get("conversation_id") == "conv_bg_observable"
            ),
            None,
        )
        if (
            checkpoint is not None
            and completed is not None
            and completed.get("target_covered_seq") == checkpoint.get("covered_until_seq")
        ):
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("background summarization did not persist the matching observable checkpoint")

    scheduled = next(data for message, data in logs if message == "Background summarization scheduled")
    assert scheduled is not None
    assert completed is not None
    assert checkpoint is not None
    assert scheduled["conversation_id"] == "conv_bg_observable"
    assert scheduled["parent_call_id"] is None
    assert scheduled["root_call_id"] == "root_bg_observable"
    assert scheduled["trigger_reason"] == "context_usage_threshold"
    assert scheduled["mode"] == "cold_start"
    assert completed["conversation_id"] == "conv_bg_observable"
    assert completed["parent_call_id"] is None
    assert completed["root_call_id"] == "root_bg_observable"
    assert completed["checkpoint_persisted"] is True
    assert isinstance(completed["compacted_count"], int)
    assert completed["compacted_count"] > 0
    assert completed["target_covered_seq"] == checkpoint["covered_until_seq"]
    assert len(llm.contexts) == 1
    assert getattr(llm.contexts[0], "call_id", None) == "root_bg_observable"
    assert getattr(llm.contexts[0], "root_call_id", None) == "root_bg_observable"


@pytest.mark.asyncio
async def test_background_summarize_callback_runs_and_checkpoint_persists(monkeypatch):
    store = _install_checkpoint_store(monkeypatch)
    install_root_checkpoint_boundary(monkeypatch, store)
    manager, _llm = _build_manager()
    scheduled: list[str] = []
    tasks: list[asyncio.Task[None]] = []
    callback_calls: list[bool] = []

    def _probe(coro, *, description: str, on_error=None):  # noqa: ANN001
        assert on_error is None
        scheduled.append(description)
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    async def _resolve_summary(**kwargs):  # noqa: ANN003
        kwargs["material_sink"]["messages"] = [{SEQ_KEY: 4}]
        return "summary text"

    def _callback() -> None:
        callback_calls.append(True)

    monkeypatch.setattr("framework.agents.conversation_memory.fire_and_forget", _probe)
    monkeypatch.setattr(manager, "_resolve_summary_text", _resolve_summary)

    with _bound_test_root("conv_bg_callback_ok", "root-callback-ok"):
        await manager._schedule_background_summarization(
            old_msgs=_stamp_seqs(_long_history())[:5],
            conversation_seqs=[1, 2, 3, 4, 5, 6],
            conversation_seq_is_real=[True, True, True, True, True, True],
            target_covered_count=4,
            target_covered_seq=4,
            existing_checkpoint=None,
            conversation_id="conv_bg_callback_ok",
            root_call_id="root-callback-ok",
            trigger_reason="context_usage_threshold",
            on_scheduled=_callback,
        )

    await asyncio.gather(*tasks)

    assert scheduled == ["background conversation summarization"]
    assert callback_calls == [True]
    assert store["conv_bg_callback_ok"]["summary_text"] == "summary text"


@pytest.mark.asyncio
async def test_background_summarize_schedule_callback_errors_are_logged(monkeypatch):
    store = _install_checkpoint_store(monkeypatch)
    install_root_checkpoint_boundary(monkeypatch, store)
    manager, _llm = _build_manager()
    scheduled: list[str] = []
    tasks: list[asyncio.Task[None]] = []
    warnings: list[tuple[str, dict[str, object] | None]] = []

    def _warning(message: str, data: dict[str, object] | None = None) -> None:
        warnings.append((message, data))

    def _probe(coro, *, description: str, on_error=None):  # noqa: ANN001
        assert on_error is None
        scheduled.append(description)
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    async def _resolve_summary(**kwargs):  # noqa: ANN003
        kwargs["material_sink"]["messages"] = [{SEQ_KEY: 4}]
        return "summary text"

    def _bad_callback() -> None:
        raise RuntimeError("callback crash")

    monkeypatch.setattr("framework.agents.conversation_memory.fire_and_forget", _probe)
    monkeypatch.setattr("framework.agents.conversation_memory.logger.warning", _warning)
    monkeypatch.setattr(manager, "_resolve_summary_text", _resolve_summary)

    with _bound_test_root("conv_bg_callback_crash", "root-callback-crash"):
        await manager._schedule_background_summarization(
            old_msgs=_stamp_seqs(_long_history())[:5],
            conversation_seqs=[1, 2, 3, 4, 5, 6],
            conversation_seq_is_real=[True, True, True, True, True, True],
            target_covered_count=4,
            target_covered_seq=4,
            existing_checkpoint=None,
            conversation_id="conv_bg_callback_crash",
            root_call_id="root-callback-crash",
            trigger_reason="context_usage_threshold",
            on_scheduled=_bad_callback,
        )

    await asyncio.gather(*tasks)

    assert scheduled == ["background conversation summarization"]
    assert store["conv_bg_callback_crash"]["summary_text"] == "summary text"
    callback_warnings = [
        data for message, data in warnings if message == "Background summarization schedule callback failed"
    ]
    assert len(callback_warnings) == 1
    warning_data = callback_warnings[0]
    assert warning_data is not None
    assert warning_data["conversation_id"] == "conv_bg_callback_crash"
    assert warning_data["error"] == "callback crash"
    assert warning_data["error_type"] == "RuntimeError"
    assert warning_data["trigger_reason"] == "context_usage_threshold"


@pytest.mark.asyncio
async def test_background_summarize_unhandled_errors_are_logged(monkeypatch):
    _install_checkpoint_store(monkeypatch)
    manager, _llm = _build_manager()
    scheduled: list[str] = []
    tasks: list[asyncio.Task[None]] = []
    warnings: list[tuple[str, dict[str, str] | None]] = []

    def _warning(message: str, data: dict[str, str] | None = None) -> None:
        warnings.append((message, data))

    def _probe(coro, *, description: str, on_error=None):  # noqa: ANN001
        assert on_error is None
        scheduled.append(description)
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    async def _boom(**kwargs):  # noqa: ANN003, ARG001
        raise TypeError("summary crash")

    monkeypatch.setattr("framework.agents.conversation_memory.fire_and_forget", _probe)
    monkeypatch.setattr("framework.agents.conversation_memory.logger.warning", _warning)
    monkeypatch.setattr(manager, "_resolve_summary_text", _boom)

    await manager._schedule_background_summarization(
        old_msgs=_long_history(),
        conversation_seqs=[1, 2, 3, 4, 5, 6],
        conversation_seq_is_real=[True, True, True, True, True, True],
        target_covered_count=4,
        target_covered_seq=4,
        existing_checkpoint=None,
        conversation_id="conv_bg_crash",
        checkpoint_scope_key="unit-scope",
        trigger_reason="context_usage_threshold",
    )

    await asyncio.gather(*tasks)

    assert scheduled == ["background conversation summarization"]
    assert len(warnings) == 1
    assert warnings[0][0] == "Background summarization failed"
    warning_data = warnings[0][1]
    assert warning_data is not None
    assert warning_data["conversation_id"] == "conv_bg_crash"
    assert warning_data["error"] == "summary crash"
    assert warning_data["error_type"] == "TypeError"
    assert warning_data["trigger_reason"] == "context_usage_threshold"
    assert warning_data["mode"] == "cold_start"
    assert warning_data["target_covered_seq"] == 4
    assert warning_data["compacted_count"] == 4


@pytest.mark.asyncio
async def test_background_summarize_cancelled_errors_propagate(monkeypatch):
    _install_checkpoint_store(monkeypatch)
    manager, _llm = _build_manager()
    scheduled: list[str] = []
    tasks: list[asyncio.Task[None]] = []
    warnings: list[tuple[str, dict[str, str] | None]] = []

    def _warning(message: str, data: dict[str, str] | None = None) -> None:
        warnings.append((message, data))

    def _probe(coro, *, description: str, on_error=None):  # noqa: ANN001
        assert on_error is None
        scheduled.append(description)
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    async def _cancel(**kwargs):  # noqa: ANN003, ARG001
        raise asyncio.CancelledError()

    monkeypatch.setattr("framework.agents.conversation_memory.fire_and_forget", _probe)
    monkeypatch.setattr("framework.agents.conversation_memory.logger.warning", _warning)
    monkeypatch.setattr(manager, "_resolve_summary_text", _cancel)

    await manager._schedule_background_summarization(
        old_msgs=_long_history(),
        conversation_seqs=[1, 2, 3, 4, 5, 6],
        conversation_seq_is_real=[True, True, True, True, True, True],
        target_covered_count=4,
        target_covered_seq=4,
        existing_checkpoint=None,
        conversation_id="conv_bg_cancel",
        checkpoint_scope_key="unit-scope",
    )

    results = await asyncio.gather(*tasks, return_exceptions=True)

    assert scheduled == ["background conversation summarization"]
    assert len(results) == 1
    assert isinstance(results[0], asyncio.CancelledError)
    assert warnings == []


@pytest.mark.asyncio
async def test_second_call_after_background_hits_checkpoint_fast_path(monkeypatch):
    """After the background task lands, the next call reuses the checkpoint."""
    store = _install_checkpoint_store(monkeypatch)
    install_root_checkpoint_boundary(monkeypatch, store)
    manager, llm = _build_manager()

    history = _long_history()

    # First call: returns immediately, schedules background task
    with _bound_test_root("conv_second_turn", "root-second-turn"):
        await manager.manage_conversation_history(
            _stamp_seqs(history),
            conversation_id="conv_second_turn",
            summarize_even_if_under_limit=True,
            allow_background_cold_start=True,
            root_call_id="root-second-turn",
        )

    # Wait for background
    for _ in range(20):
        if "conv_second_turn" in store:
            break
        await asyncio.sleep(0.05)
    assert "conv_second_turn" in store
    assert len(llm.prompts) == 1

    # Second call with the same history: should hit the checkpoint fast path
    with _bound_test_root("conv_second_turn", "root-second-turn"):
        pruned = await manager.manage_conversation_history(
            _stamp_seqs(history),
            conversation_id="conv_second_turn",
            summarize_even_if_under_limit=True,
            allow_background_cold_start=True,
            root_call_id="root-second-turn",
        )
    # No new summarization prompt
    assert len(llm.prompts) == 1
    # The checkpoint's existing summary is prepended as a system event.
    _assert_conversation_summary_event(pruned[1])


@pytest.mark.asyncio
async def test_background_cold_start_defaults_to_correctness_first(monkeypatch):
    from framework.agents.agent import Agent
    from framework.models.executable import ExecutionContext

    agent = Agent(
        name="TestAgent", llm_service=types.SimpleNamespace(), keep_messages=2, llm_config={"model": "openai/gpt-5.4"}
    )
    calls: list[dict[str, object]] = []

    async def _capture_history(history, **kwargs):  # noqa: ANN001
        calls.append(dict(kwargs))
        return history

    agent.memory_manager.manage_conversation_history = _capture_history
    context = ExecutionContext(
        call_id="test_background_default",
        conversation_history=[
            {"role": "user", "content": "u1", SEQ_KEY: 1},
            {"role": "assistant", "content": "a1", SEQ_KEY: 2},
            {"role": "user", "content": "u2", SEQ_KEY: 3},
            {"role": "assistant", "content": "a2", SEQ_KEY: 4},
        ],
    )

    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)

    async for _ in agent._do("u3", context):
        pass

    assert calls and calls[0]["allow_background_cold_start"] is False


@pytest.mark.asyncio
async def test_background_cold_start_is_only_enabled_when_explicitly_requested(monkeypatch):
    from framework.agents.agent import Agent
    from framework.models.executable import ExecutionContext

    agent = Agent(
        name="TestAgent", llm_service=types.SimpleNamespace(), keep_messages=2, llm_config={"model": "openai/gpt-5.4"}
    )
    calls: list[dict[str, object]] = []

    async def _capture_history(history, **kwargs):  # noqa: ANN001
        calls.append(dict(kwargs))
        return history

    agent.memory_manager.manage_conversation_history = _capture_history
    context = ExecutionContext(
        call_id="test_background_opt_in",
        conversation_history=[
            {"role": "user", "content": "u1", SEQ_KEY: 1},
            {"role": "assistant", "content": "a1", SEQ_KEY: 2},
            {"role": "user", "content": "u2", SEQ_KEY: 3},
            {"role": "assistant", "content": "a2", SEQ_KEY: 4},
        ],
    )

    monkeypatch.setattr(Agent, "_process_chat_turn", _fake_process_chat_turn)

    async for _ in agent._do("u3", context, allow_background_cold_start_summary=True):
        pass

    assert calls and calls[0]["allow_background_cold_start"] is True
