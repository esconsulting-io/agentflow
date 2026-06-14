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
        reasoning_effort=None,  # noqa: ARG002
        model_use_case=None,  # noqa: ARG002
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
            max_conversation_messages=4,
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
            max_conversation_messages=4,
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
            max_conversation_messages=4,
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
    # 40 distinct messages, identity-stable across the run (same dict objects
    # passed every call) so both the hit and miss paths are exercised. Content
    # length is the expected per-message token count.
    base_messages = [{"role": "user", "content": f"m{i}-" + ("x" * (i + 1))} for i in range(40)]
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
    # would return a stale count for the wrong message id.
    for counts in results:
        assert counts == expected_counts
    # Memo stayed within its bound through all the concurrent eviction churn.
    assert len(shared_memo) <= memo_max_entries
