"""Tests for ``fit_recent_tail_to_budget`` and ``HistoryBudgetExceeded``.

The token-budget ceiling kicks in inside ``_manage_history_core`` AFTER
``_calculate_recent_count`` produces the count-based recent slice. It
recursively drops the OLDEST messages in the tail until the slice fits
the per-call token budget, with tool-boundary protection.

Real LiteLLM token-counting is slow under unit-test conditions, so these
tests stub ``_count_message_tokens`` with a deterministic byte counter.
The real counter is exercised by integration profiles.
"""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import threading
import time
import types

import pytest

import framework.agents.conversation_memory as conv_memory
from framework.agents.conversation_memory import (
    HISTORY_GAP_RETRIEVAL_DIRECTIVE,
    ConversationMemoryManager,
    HistoryBudgetExceeded,
    MemoryConfig,
    _per_message_token_counts,
    fit_recent_tail_to_budget,
)
from framework.agents.message_seq import SEQ_KEY
from framework.services.conversation_service import ConversationService

pytestmark = pytest.mark.unit


def _byte_token_count(messages: list[dict], model: str) -> int:  # noqa: ARG001
    """Deterministic ~tokens-per-message stand-in: count chars in content."""
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content)
        for tc in msg.get("tool_calls") or []:
            args = tc.get("function", {}).get("arguments")
            if isinstance(args, str):
                total += len(args)
    return total


@pytest.fixture(autouse=True)
def _stub_token_counter(monkeypatch):
    """Replace the LiteLLM token counter with a fast deterministic stand-in."""
    monkeypatch.setattr(conv_memory, "_count_message_tokens", _byte_token_count)


# ---------------------------------------------------------------------------
# Fake LLM service for ``_manage_history_core`` summarization paths
# ---------------------------------------------------------------------------


class _FakeLLMService:
    def __init__(self):
        self.prompts: list[str] = []

    async def create_chat_completion(
        self,
        *,
        messages,
        model,  # noqa: ARG002
        temperature,  # noqa: ARG002
        stream,  # noqa: ARG002
        max_tokens,  # noqa: ARG002
        reasoning_effort=None,  # noqa: ARG002  # noqa: ARG002
        context=None,  # noqa: ARG002
    ):
        self.prompts.append(messages[0]["content"])
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=f"summary-{len(self.prompts)}"))]
        )


def _stamp_seqs(history: list[dict]) -> list[dict]:
    """Stamp synthetic ``_seq`` on dicts: none for system, incrementing for others."""
    counter = 0
    for msg in history:
        if msg.get("role") == "system":
            msg.pop(SEQ_KEY, None)
        else:
            counter += 1
            msg[SEQ_KEY] = counter
    return history


def _install_checkpoint_store(monkeypatch) -> dict[str, dict]:
    store: dict[str, dict] = {}

    async def _get(conversation_id: str):
        return store.get(conversation_id)

    async def _cas(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        current = store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        store[conversation_id] = checkpoint
        return True

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_cas))
    return store


def _stub_system_events(monkeypatch) -> None:
    async def _add(**_kwargs):
        return None

    monkeypatch.setattr(ConversationService, "add_system_event_part", staticmethod(_add))


# ---------------------------------------------------------------------------
# fit_recent_tail_to_budget — direct unit tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fit_recent_tail_no_max_tokens_passthrough():
    """``max_tokens=None`` (model has no registered context window) → passthrough."""
    msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    result = await fit_recent_tail_to_budget(msgs, max_tokens=None, model="unknown-model")
    assert result == msgs


@pytest.mark.asyncio
async def test_fit_recent_tail_under_budget_passthrough():
    """Tail under budget → unchanged."""
    msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    result = await fit_recent_tail_to_budget(msgs, max_tokens=10_000, model="openai/gpt-5.4")
    assert len(result) == 2


@pytest.mark.asyncio
async def test_fit_recent_tail_recursively_shrinks_until_under_budget():
    """Tail over budget → drop oldest until it fits."""
    big = "x" * 100
    msgs = [
        {"role": "user", "content": big},
        {"role": "assistant", "content": big},
        {"role": "user", "content": big},
        {"role": "assistant", "content": "small"},
    ]
    # Budget tighter than 4 big messages — recursive shrink.
    result = await fit_recent_tail_to_budget(msgs, max_tokens=200, model="openai/gpt-5.4")
    assert len(result) < len(msgs)
    # Most recent message preserved.
    assert result[-1]["content"] == "small"


@pytest.mark.asyncio
async def test_fit_recent_tail_tool_boundary_protection_drops_orphaned_tool():
    """If shrinking exposes a tool-message head, also drop it."""
    big = "x" * 100
    msgs = [
        {"role": "user", "content": big},
        {
            "role": "assistant",
            "content": big,
            "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "f", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "t1", "content": big},
        {"role": "assistant", "content": "small"},
    ]
    result = await fit_recent_tail_to_budget(msgs, max_tokens=200, model="openai/gpt-5.4")
    # Resulting head is never a tool message — would be invalid for the LLM.
    if result:
        assert result[0]["role"] != "tool"


@pytest.mark.asyncio
async def test_fit_recent_tail_strips_leading_orphan_tool_head_without_trim():
    """A tail that already begins with one-or-more orphan ``tool`` messages and
    is under budget (so the trim loop never runs) must still have its leading
    orphan tools stripped — the in-loop guard never fires here, so the
    post-trim sweep is the only thing that prevents handing the LLM a history
    that begins mid tool-turn (provider 400)."""
    msgs = [
        {"role": "tool", "tool_call_id": "t1", "content": "tool-one"},
        {"role": "tool", "tool_call_id": "t2", "content": "tool-two"},
        {"role": "assistant", "content": "final"},
    ]
    result = await fit_recent_tail_to_budget(msgs, max_tokens=10_000, model="openai/gpt-5.4")
    assert [m["role"] for m in result] == ["assistant"]
    assert result[0]["content"] == "final"


@pytest.mark.asyncio
async def test_fit_recent_tail_all_tool_head_collapses_to_empty():
    """If stripping leading orphan tools empties the tail, return ``[]`` so the
    caller raises a terminal ``HistoryBudgetExceeded``."""
    msgs = [
        {"role": "tool", "tool_call_id": "t1", "content": "a"},
        {"role": "tool", "tool_call_id": "t2", "content": "b"},
    ]
    result = await fit_recent_tail_to_budget(msgs, max_tokens=10_000, model="openai/gpt-5.4")
    assert result == []


@pytest.mark.asyncio
async def test_fit_recent_tail_single_message_over_budget_returns_single_msg():
    """Single message larger than budget → returns single-message list.

    Caller (``_manage_history_core`` / ``reactive_recovery``) detects this
    and raises ``HistoryBudgetExceeded``.
    """
    huge = "x" * 1_000
    msgs = [{"role": "user", "content": huge}]
    result = await fit_recent_tail_to_budget(msgs, max_tokens=100, model="openai/gpt-5.4")
    assert len(result) == 1
    assert result[0]["content"] == huge


@pytest.mark.asyncio
async def test_fit_recent_tail_empty_input():
    assert await fit_recent_tail_to_budget([], max_tokens=100, model="openai/gpt-5.4") == []


@pytest.mark.asyncio
async def test_fit_recent_tail_reuses_token_memo_across_rebuilt_seq_messages(monkeypatch):
    """Fresh dicts rebuilt from the same persisted parts should hit the memo."""
    counted_seqs: list[int] = []

    def _count_with_seq_log(messages: list[dict], model: str) -> int:  # noqa: ARG001
        assert len(messages) == 1
        counted_seqs.append(messages[0][SEQ_KEY])
        return _byte_token_count(messages, model)

    monkeypatch.setattr(conv_memory, "_count_message_tokens", _count_with_seq_log)

    memo: OrderedDict = OrderedDict()
    memo_lock = threading.Lock()

    first_rebuild = [{"role": "user", "content": f"message {seq}", SEQ_KEY: seq} for seq in range(1, 61)]
    second_rebuild = [{"role": "user", "content": f"message {seq}", SEQ_KEY: seq} for seq in range(1, 61)]

    first_result = await fit_recent_tail_to_budget(
        first_rebuild,
        max_tokens=10_000,
        model="openai/gpt-5.4",
        token_memo=memo,
        token_memo_max_entries=100,
        token_memo_lock=memo_lock,
    )
    assert first_result == first_rebuild
    assert counted_seqs == list(range(1, 61))

    second_result = await fit_recent_tail_to_budget(
        second_rebuild,
        max_tokens=10_000,
        model="openai/gpt-5.4",
        token_memo=memo,
        token_memo_max_entries=100,
        token_memo_lock=memo_lock,
    )
    assert second_result == second_rebuild
    assert counted_seqs == list(range(1, 61))


@pytest.mark.asyncio
async def test_count_outbound_context_tokens_reuses_history_and_counts_tools_and_thinking(monkeypatch):
    """The final guard must price non-history provider payload without recounting history."""
    counted: list[dict] = []

    def _count_provider_payload(messages: list[dict], model: str) -> int:  # noqa: ARG001
        counted.extend(messages)
        total = 0
        for message in messages:
            total += len(message.get("content") or "")
            total += len(str(message.get("thinking_blocks") or ""))
        return total

    monkeypatch.setattr(conv_memory, "_count_message_tokens", _count_provider_payload)
    memo: OrderedDict = OrderedDict()
    memo_lock = threading.Lock()
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {}}}]
    first_messages = [
        {"role": "user", "content": "history", SEQ_KEY: 1},
        {"role": "assistant", "content": "answer", "thinking_blocks": [{"signature": "signed"}], SEQ_KEY: 2},
    ]
    second_messages = [dict(message) for message in first_messages]

    manager = ConversationMemoryManager()
    manager._token_count_memo = memo
    manager._token_memo_lock = memo_lock
    monkeypatch.setattr(
        conv_memory,
        "_litellm_token_counter",
        lambda *, model, messages=None, text=None, tools=None: (  # noqa: ARG005
            _count_provider_payload(messages or [], model) + (len(str(tools)) if tools else 0)
        ),
    )

    first_total = await manager.count_outbound_context_tokens(
        first_messages,
        tools=tools,
        model="openai/gpt-5.4",
    )
    second_total = await manager.count_outbound_context_tokens(
        second_messages,
        tools=tools,
        model="openai/gpt-5.4",
    )

    assert first_total == second_total
    expected_message_tokens = sum(
        len(message.get("content") or "") + len(str(message.get("thinking_blocks") or "")) for message in first_messages
    )
    assert first_total == expected_message_tokens + len(str(tools))
    assert [message.get(SEQ_KEY) for message in counted if SEQ_KEY in message] == [1, 2, 2]


@pytest.mark.asyncio
async def test_manage_history_core_second_turn_reuses_seq_token_memo(monkeypatch):
    """Turn-start memory on a rebuilt long conversation should not recount the tail."""
    counted_messages: list[str] = []

    def _count_with_content_log(messages: list[dict], model: str) -> int:  # noqa: ARG001
        assert len(messages) == 1
        counted_messages.append(messages[0]["content"])
        return _byte_token_count(messages, model)

    monkeypatch.setattr(conv_memory, "_count_message_tokens", _count_with_content_log)
    monkeypatch.setattr(conv_memory, "get_model_context_window", lambda _model: 100_000)

    manager = ConversationMemoryManager(config=MemoryConfig(keep_messages=100, enable_summarization=False))

    def _rebuilt_history() -> list[dict]:
        return [{"role": "user", "content": f"message {seq}", SEQ_KEY: seq} for seq in range(1, 101)]

    first_result = await manager._manage_history_core(
        history=_rebuilt_history(),
        conversation_id="conversation-1",
        persist_checkpoint=False,
        checkpoint_scope_key=None,
        force_refresh_summary=False,
        active_model="openai/gpt-5.4",
    )
    assert len(first_result) == 100
    assert len(counted_messages) == 100

    second_result = await manager._manage_history_core(
        history=_rebuilt_history(),
        conversation_id="conversation-1",
        persist_checkpoint=False,
        checkpoint_scope_key=None,
        force_refresh_summary=False,
        active_model="openai/gpt-5.4",
    )
    assert len(second_result) == 100
    assert len(counted_messages) == 100


def test_token_memo_is_scoped_to_exact_model(monkeypatch):
    counted_models: list[str] = []

    def _count_by_model(messages: list[dict], model: str) -> int:  # noqa: ARG001
        counted_models.append(model)
        return 3 if model == "openai/gpt-5.4" else 30

    monkeypatch.setattr(conv_memory, "_count_message_tokens", _count_by_model)
    memo: OrderedDict = OrderedDict()
    memo_lock = threading.Lock()
    message = {"role": "user", "content": "abc", SEQ_KEY: 1}

    assert _per_message_token_counts([message], "openai/gpt-5.4", memo, 10, memo_lock) == [3]
    assert _per_message_token_counts([dict(message)], "anthropic/claude-opus-4-6", memo, 10, memo_lock) == [30]
    assert counted_models == ["openai/gpt-5.4", "anthropic/claude-opus-4-6"]


# ---------------------------------------------------------------------------
# max_history_tokens_for — reserves system prefix + summary out of the budget
# ---------------------------------------------------------------------------


def test_max_history_tokens_for_caps_tail_by_window_room(monkeypatch):
    """The tail budget is ``min(window * pct, window - prefix - summary_reserve)``.

    On a large window the percentage slice is the binding cap (the window has
    ample room after prefix+summary), so reserving prefix/summary does NOT cut
    into the tail — the tail keeps its full ``recent_tail_pct`` slice."""
    monkeypatch.setattr(conv_memory, "get_model_context_window", lambda _model: 100_000)
    config = MemoryConfig(recent_tail_pct=0.40, summary_max_tokens=10_000)

    # No summary emitted (reserve 0) and no prefix → full percentage slice.
    base = config.max_history_tokens_for("openai/gpt-5.4")
    assert base == int(100_000 * 0.40)

    # Even with a prefix and a reserved summary, the 40% slice still fits in the
    # remaining window room (100k - 5k - 10k = 85k >= 40k), so the slice wins.
    with_prefix = config.max_history_tokens_for("openai/gpt-5.4", prefix_tokens=5_000, summary_reserve_tokens=10_000)
    assert with_prefix == int(100_000 * 0.40)
    # The assembled history still fits the window: tail + prefix + summary.
    assert with_prefix + 5_000 + 10_000 <= 100_000


def test_max_history_tokens_for_no_summary_keeps_full_slice(monkeypatch):
    """When no summary is prepended (``summary_reserve_tokens=0``) a large-window
    model keeps its full percentage tail — the regression that unconditionally
    subtracted the summary cap (losing ~27% of a 128k tail) must not recur."""
    monkeypatch.setattr(conv_memory, "get_model_context_window", lambda _model: 131_072)
    config = MemoryConfig(recent_tail_pct=0.40, summary_max_tokens=10_000)
    # No summary, small prefix → tail is the full 40% slice, not slice - 10k.
    budget = config.max_history_tokens_for("openai/gpt-5.4", prefix_tokens=200, summary_reserve_tokens=0)
    assert budget == int(131_072 * 0.40)


def test_max_history_tokens_for_small_window_keeps_nonzero_tail(monkeypatch):
    """A small-window model must keep a usable nonzero tail.

    The regression computed ``int(window*pct) - prefix - summary_cap`` which
    floored a 16,385-window model to 0 (3200-ish slice minus a 10k summary cap),
    collapsing every history pass to a terminal budget error. The correct
    ``min(window*pct, window - prefix - summary_reserve)`` keeps the tail
    bounded by the room actually left in the window."""
    monkeypatch.setattr(conv_memory, "get_model_context_window", lambda _model: 16_385)
    config = MemoryConfig(recent_tail_pct=0.40, summary_max_tokens=10_000)
    # Summary reserved: min(6554, 16385 - 50 - 10000 = 6335) = 6335 — nonzero.
    with_summary = config.max_history_tokens_for("openai/gpt-5.4", prefix_tokens=50, summary_reserve_tokens=10_000)
    assert with_summary == 16_385 - 50 - 10_000
    assert with_summary > 0
    # No summary: the full 40% slice (6554) is the binding cap.
    without_summary = config.max_history_tokens_for("openai/gpt-5.4", prefix_tokens=50, summary_reserve_tokens=0)
    assert without_summary == int(16_385 * 0.40)


def test_max_history_tokens_for_floors_at_zero_only_when_window_full(monkeypatch):
    """The budget floors at 0 (never negative) only when prefix+summary already
    consume the entire window — a pathological case, NOT a normal small model."""
    monkeypatch.setattr(conv_memory, "get_model_context_window", lambda _model: 8_000)
    config = MemoryConfig(recent_tail_pct=0.40, summary_max_tokens=10_000)
    # prefix(500) + summary(10_000) > window(8_000) → no room left → 0.
    assert config.max_history_tokens_for("openai/gpt-5.4", prefix_tokens=500, summary_reserve_tokens=10_000) == 0
    # But with no summary reserved the same window keeps its full 40% slice.
    assert config.max_history_tokens_for("openai/gpt-5.4", prefix_tokens=500, summary_reserve_tokens=0) == int(
        8_000 * 0.40
    )


def test_max_history_tokens_for_unknown_window_uses_conservative_cap(monkeypatch):
    monkeypatch.setattr(conv_memory, "get_model_context_window", lambda _model: None)
    config = MemoryConfig(recent_tail_pct=0.40, summary_max_tokens=10_000)
    warning_calls: list[tuple[tuple, dict]] = []

    def _warning(*args, **kwargs):  # noqa: ANN002, ANN003
        warning_calls.append((args, kwargs))

    monkeypatch.setattr(conv_memory.logger, "warning", _warning)

    budget = config.max_history_tokens_for("unknown-model", prefix_tokens=999)

    assert budget == int(conv_memory.UNKNOWN_MODEL_CONTEXT_WINDOW_TOKENS * 0.40)
    assert warning_calls == [
        (
            ("Model context window is not registered; applying conservative history cap",),
            {
                "event": "conversation_memory.context_window_unknown",
                "data": {
                    "model": "unknown-model",
                    "fallback_context_window": conv_memory.UNKNOWN_MODEL_CONTEXT_WINDOW_TOKENS,
                },
            },
        )
    ]


@pytest.mark.asyncio
async def test_manage_core_budget_accounts_for_large_system_prefix(monkeypatch):
    """A large system prefix reserves window room for the assembled
    ``front + summary + recent tail`` WITHOUT starving the tail: the prefix is
    capped out of the *remaining* window room, not subtracted from the tail's
    percentage slice. A normal conversation on a small window still completes
    and keeps a nonzero recent tail."""
    _install_checkpoint_store(monkeypatch)
    _stub_system_events(monkeypatch)
    # Small fake window so a modest prefix dominates the budget.
    window = 4_000
    monkeypatch.setattr(conv_memory, "get_model_context_window", lambda _model: window)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
            recent_tail_pct=0.40,
            summary_max_tokens=200,
        ),
        llm_service=llm,
    )

    big_system = "S" * 1_000
    history = [
        {"role": "system", "content": big_system},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "x" * 600},
    ]

    pruned = await manager.manage_conversation_history(
        _stamp_seqs(history),
        conversation_id="conv_big_prefix",
        active_model="openai/gpt-5.4",
    )

    # System prefix anchored, the recent tail survived (nonzero), and the whole
    # assembled history fits the window.
    assert pruned[0]["content"] == big_system
    assert any(m.get("content") == "x" * 600 for m in pruned)
    assert _byte_token_count(pruned, "openai/gpt-5.4") <= window


@pytest.mark.asyncio
async def test_manage_core_assembled_history_fits_window_with_prefix_and_summary(monkeypatch):
    """End-to-end: with a real summary prepended, the assembled
    ``front + summary + tail`` token count stays within the model window."""
    _install_checkpoint_store(monkeypatch)
    _stub_system_events(monkeypatch)
    window = 4_000
    monkeypatch.setattr(conv_memory, "get_model_context_window", lambda _model: window)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
            recent_tail_pct=0.40,
            summary_max_tokens=200,
        ),
        llm_service=llm,
    )

    history = [
        {"role": "system", "content": "S" * 300},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "x" * 100},
    ]

    pruned = await manager.manage_conversation_history(
        _stamp_seqs(history),
        conversation_id="conv_fits_window",
        active_model="openai/gpt-5.4",
    )
    # The whole assembled history (system + summary + tail) fits the window.
    assert _byte_token_count(pruned, "openai/gpt-5.4") <= window


@pytest.mark.asyncio
async def test_manage_core_small_window_completes_with_nonzero_tail_and_summary(monkeypatch):
    """Regression guard: a ~16k-window model must complete a history-management
    pass WITHOUT ``HistoryBudgetExceeded`` for a normal conversation, keep a
    nonzero recent tail, prepend a summary, and have the assembled
    ``front + summary + tail`` fit the window.

    The over-correcting fix sized the tail budget as
    ``int(window*pct) - prefix - summary_cap`` which, for a 16,385 window,
    floored to 0 → ``fit_recent_tail_to_budget`` trimmed to one message →
    ``HistoryBudgetExceeded``. Correct accounting keeps the tail."""
    _install_checkpoint_store(monkeypatch)
    _stub_system_events(monkeypatch)
    window = 16_385
    monkeypatch.setattr(conv_memory, "get_model_context_window", lambda _model: window)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
            recent_tail_pct=0.40,
            summary_max_tokens=10_000,
        ),
        llm_service=llm,
    )

    history = [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2 " + ("y" * 400)},
        {"role": "assistant", "content": "a2 " + ("z" * 400)},
    ]

    pruned = await manager.manage_conversation_history(
        _stamp_seqs(history),
        conversation_id="conv_16k_window",
        active_model="openai/gpt-5.4",
        summarize_even_if_under_limit=True,
    )

    # A summary was prepended and the recent tail survived (nonzero).
    assert any("<conversation_summary>" in (m.get("content") or "") for m in pruned)
    assert any("z" * 400 in (m.get("content") or "") for m in pruned)
    # The assembled history fits the model window.
    assert _byte_token_count(pruned, "openai/gpt-5.4") <= window
    # The LLM summarizer was actually invoked (a summary was built, not skipped).
    assert llm.prompts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enable_summarization", "with_llm_service"),
    [
        (False, True),  # summarization disabled → no real summary prepended
        (True, False),  # no llm_service → no real summary prepended
    ],
)
async def test_manage_core_small_window_no_summary_path_keeps_full_tail(
    monkeypatch, enable_summarization, with_llm_service
):
    """Regression guard (complements the summary-present case above): when older
    messages exist (``target_covered_count > 0``) but NO real summary will be
    prepended this pass — because summarization is disabled or there is no
    ``llm_service`` — the tail budget must NOT reserve ``summary_max_tokens``.

    A large system prefix (~6400) on a 16,385 window leaves
    ``16385 - 6400 - 10000 < 0`` room once a phantom summary is reserved, so the
    buggy unconditional reserve floored the tail budget to 0 →
    ``fit_recent_tail_to_budget`` collapsed the tail → ``HistoryBudgetExceeded``,
    re-introducing the exact regression this branch fixes. With the reserve gated
    on a summary actually being prepended, the tail keeps its full 40% slice, the
    pass completes, and a notice (not a summary) precedes a nonzero tail."""
    _install_checkpoint_store(monkeypatch)
    _stub_system_events(monkeypatch)
    window = 16_385
    monkeypatch.setattr(conv_memory, "get_model_context_window", lambda _model: window)

    llm = _FakeLLMService() if with_llm_service else None
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
            recent_tail_pct=0.40,
            summary_max_tokens=10_000,
            enable_summarization=enable_summarization,
        ),
        llm_service=llm,
    )

    # Prefix large enough that reserving the 10k summary cap would leave the
    # window with no room (16385 - 6400 - 10000 < 0 → buggy budget floored to 0),
    # yet the tail comfortably fits when the phantom reserve is dropped.
    big_system = "S" * 6_400
    history = [
        {"role": "system", "content": big_system},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2 " + ("y" * 400)},
        {"role": "assistant", "content": "a2 " + ("z" * 400)},
    ]

    # Must NOT raise HistoryBudgetExceeded — the whole point of the gating fix.
    pruned = await manager.manage_conversation_history(
        _stamp_seqs(history),
        conversation_id="conv_16k_no_summary",
        active_model="openai/gpt-5.4",
        summarize_even_if_under_limit=True,
    )

    # System prefix anchored and the recent tail survived (nonzero) — the tail
    # kept its full slice because no summary reserve was taken.
    assert pruned[0]["content"] == big_system
    assert any("z" * 400 in (m.get("content") or "") for m in pruned)
    # No real summary was prepended; older messages were noted instead.
    assert not any("<conversation_summary>" in (m.get("content") or "") for m in pruned)
    drop_notice = next(
        m.get("content") or "" for m in pruned if "dropped from the current context" in (m.get("content") or "")
    )
    assert "Some earlier messages in this chat" in drop_notice
    assert HISTORY_GAP_RETRIEVAL_DIRECTIVE in drop_notice
    # The summarizer LLM was never invoked on the no-summary path.
    if with_llm_service:
        assert not llm.prompts


# ---------------------------------------------------------------------------
# _manage_history_core integration — raises HistoryBudgetExceeded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manage_core_raises_history_budget_exceeded_when_single_msg_too_big(monkeypatch):
    """When the recent tail collapses to a single oversized message, raise."""
    _install_checkpoint_store(monkeypatch)
    _stub_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
            recent_tail_pct=0.000001,  # absurdly tight per-call budget
        ),
        llm_service=llm,
    )

    huge = "x" * 5_000
    history = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": huge},
    ]

    with pytest.raises(HistoryBudgetExceeded) as excinfo:
        await manager.manage_conversation_history(
            _stamp_seqs(history),
            conversation_id="conv_budget_exceeded",
            active_model="openai/gpt-5.4",
            summarize_even_if_under_limit=True,
        )

    assert excinfo.value.budget_tokens >= 0
    assert excinfo.value.message_tokens > excinfo.value.budget_tokens
    assert "smaller query" in str(excinfo.value).lower() or "row limit" in str(excinfo.value).lower()


@pytest.mark.asyncio
async def test_manage_core_no_active_model_skips_token_ceiling(monkeypatch):
    """Without ``active_model``, only count-based budget applies — no ceiling enforcement."""
    _install_checkpoint_store(monkeypatch)
    _stub_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
            recent_tail_pct=0.001,
        ),
        llm_service=llm,
    )

    huge = "x" * 5_000
    history = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": huge},
    ]

    pruned = await manager.manage_conversation_history(
        _stamp_seqs(history),
        conversation_id="conv_no_active_model",
    )
    assert pruned[0]["content"] == "system prompt"
    assert any(m.get("content") == huge for m in pruned)


@pytest.mark.asyncio
async def test_manage_core_uses_fitted_when_same_length_but_different_list(monkeypatch):
    """If ``fit_recent_tail_to_budget`` returns a same-length-but-different list,
    ``recent_msgs`` must be reassigned to the fitted result.

    Guards the identity-only check against a future refactor of
    ``fit_recent_tail_to_budget`` that returns a copy of the same length
    (e.g., dropping and re-adding a tool boundary message). Without the
    reassignment the over-budget tail would be passed to the LLM.
    """
    _install_checkpoint_store(monkeypatch)
    _stub_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
            recent_tail_pct=0.5,
        ),
        llm_service=llm,
    )

    history = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "original-recent-1"},
        {"role": "assistant", "content": "original-recent-2"},
    ]

    sentinel = [
        {"role": "user", "content": "fitted-recent-1"},
        {"role": "assistant", "content": "fitted-recent-2"},
    ]

    async def _fake_fit(  # noqa: ARG001
        messages, *, max_tokens, model, token_memo=None, token_memo_max_entries=0, token_memo_lock=None
    ):
        # Return a different list of the same length (no messages dropped).
        assert len(messages) == len(sentinel)
        return sentinel

    monkeypatch.setattr(conv_memory, "fit_recent_tail_to_budget", _fake_fit)

    pruned = await manager.manage_conversation_history(
        _stamp_seqs(history),
        conversation_id="conv_same_length_swap",
        active_model="openai/gpt-5.4",
        summarize_even_if_under_limit=True,
    )

    contents = [m.get("content") for m in pruned]
    assert "fitted-recent-1" in contents
    assert "fitted-recent-2" in contents
    assert "original-recent-1" not in contents
    assert "original-recent-2" not in contents


# ---------------------------------------------------------------------------
# _per_message_token_counts — concurrency safety of the shared memo
# ---------------------------------------------------------------------------


class _YieldingOrderedDict(OrderedDict):
    """An ``OrderedDict`` that forces a GIL/thread switch at the exact seams
    the memo lock must protect.

    ``_per_message_token_counts`` does a non-atomic check-evict-insert:
    ``while len(memo) >= max: memo.popitem(last=False)`` then ``memo[key] = …``.
    CPython is free to switch threads at the bytecode boundaries between the
    ``len`` check and ``popitem``, and between ``popitem`` calls. Calling
    ``time.sleep(0)`` inside ``popitem``/``__setitem__`` makes that
    already-legal preemption deterministic rather than changing semantics. If
    the bookkeeping is held under the lock, no other thread can observe these
    intermediate states; if it is not, two threads racing the eviction guard
    drive the dict empty and the next ``popitem`` raises ``KeyError``.
    """

    def popitem(self, last=True):  # noqa: FBT002
        time.sleep(0)
        return super().popitem(last=last)

    def __setitem__(self, key, value):
        time.sleep(0)
        super().__setitem__(key, value)


@pytest.mark.asyncio
async def test_per_message_token_counts_concurrent_threads_shared_memo_under_eviction():
    """The token-count memo is shared on the manager instance and mutated from
    ``asyncio.to_thread`` workers; the sub-agent history path does not take the
    per-conversation asyncio.Lock, so two concurrent delegations can run
    ``_per_message_token_counts`` on two threadpool threads against the same
    ``OrderedDict``. Without the ``threading.Lock`` around the memo
    bookkeeping, the non-atomic check-evict-insert races: two threads both
    pass the eviction guard, both ``popitem``, and a ``popitem`` on the
    now-empty memo raises ``KeyError`` (aborting a sub-agent turn) — or the
    interleaved inserts return a stale count for the wrong message.

    Drive it from many threads at once against one shared bounded memo under
    constant eviction pressure (``memo_max_entries`` far smaller than the
    distinct message set), with a memo that makes CPython's already-legal
    bytecode-boundary preemption deterministic. Assert: no exception escapes
    any worker, every returned count exactly matches the deterministic counter
    for its message, and the memo stays within its bound.
    """
    # Stable persisted seq values exercise both the hit and eviction paths.
    base_messages = [{"role": "user", "content": f"m{i}-" + ("x" * (i + 1)), SEQ_KEY: i + 1} for i in range(40)]
    expected_counts = [len(m["content"]) for m in base_messages]

    shared_memo: _YieldingOrderedDict = _YieldingOrderedDict()
    memo_lock = threading.Lock()
    # Far smaller than 40 distinct messages → almost every miss evicts;
    # constant popitem/insert churn maximizes the race window.
    memo_max_entries = 4

    errors: list[BaseException] = []
    results: list[list[int]] = []
    results_lock = threading.Lock()
    n_threads = 12
    start = threading.Barrier(n_threads)

    def _worker() -> None:
        try:
            start.wait()
            for _ in range(20):
                counts = _per_message_token_counts(
                    base_messages,
                    "openai/gpt-5.4",
                    shared_memo,
                    memo_max_entries,
                    memo_lock,
                )
                with results_lock:
                    results.append(counts)
        except BaseException as exc:  # noqa: BLE001 — surface ANY thread failure
            with results_lock:
                errors.append(exc)

    with ThreadPoolExecutor(max_workers=n_threads) as pool:
        futures = [pool.submit(_worker) for _ in range(n_threads)]
        for f in futures:
            f.result()

    assert not errors, f"workers raised under concurrency: {errors!r}"
    assert len(results) == n_threads * 20
    # Counts must be correct regardless of interleaving — a corrupted memo
    # would return a stale count for the wrong persisted message.
    for counts in results:
        assert counts == expected_counts
    # Memo stayed within its bound through all the concurrent eviction churn.
    assert len(shared_memo) <= memo_max_entries
