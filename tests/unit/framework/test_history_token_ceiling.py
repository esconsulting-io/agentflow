"""Tests for the outbound token counter and its shared per-message memo.

Real LiteLLM token-counting is slow under unit-test conditions, so the outbound
test stubs the counter with a deterministic byte counter. The real counter is
exercised by component profiles.
"""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest

from agentflow_core import message_tokens
from agentflow_core.agents import conversation_memory
from agentflow_core.agents.conversation_memory import ConversationMemoryManager, _per_message_token_counts
from agentflow_core.model_requests.message_seq import SEQ_KEY


@pytest.mark.asyncio
async def test_count_outbound_context_tokens_reuses_history_and_counts_tools(monkeypatch):
    """The final guard must price non-history provider payload without recounting history."""
    counted: list[dict] = []

    def _count_provider_payload(messages: list[dict], model: str, _replay_scope=None) -> int:  # noqa: ARG001
        counted.extend(messages)
        total = 0
        for message in messages:
            total += len(message.get("content") or "")
            total += len(str(message.get("thinking_blocks") or ""))
        return total

    memo: OrderedDict = OrderedDict()
    memo_lock = threading.Lock()
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {}}}]
    first_messages = [
        {"role": "user", "content": "history", SEQ_KEY: 1},
        {"role": "assistant", "content": "answer", SEQ_KEY: 2},
    ]
    second_messages = [dict(message) for message in first_messages]

    manager = ConversationMemoryManager()
    manager._token_count_memo = memo
    manager._token_memo_lock = memo_lock
    monkeypatch.setattr(
        conversation_memory,
        "count_local_tokens",
        lambda *, model, messages=None, text=None, tools=None: (  # noqa: ARG005
            _count_provider_payload(messages or [], model) + (len(str(tools)) if tools else 0)
        ),
    )
    monkeypatch.setattr(message_tokens, "count_local_tokens", conversation_memory.count_local_tokens)

    first_total = await manager.count_outbound_context_tokens(
        first_messages,
        tools=tools,
        model="openai/gpt-5.4",
        replay_scope=None,
    )
    second_total = await manager.count_outbound_context_tokens(
        second_messages,
        tools=tools,
        model="openai/gpt-5.4",
        replay_scope=None,
    )

    assert first_total == second_total
    expected_message_tokens = sum(len(message.get("content") or "") for message in first_messages)
    assert first_total == expected_message_tokens + len(str(tools))
    assert [message.get(SEQ_KEY) for message in counted if SEQ_KEY in message] == [1, 2]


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
async def test_per_message_token_counts_concurrent_threads_shared_memo_under_eviction(monkeypatch):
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
    monkeypatch.setattr(
        conversation_memory,
        "count_local_tokens",
        lambda *, model, messages=None, text=None, tools=None: sum(  # noqa: ARG005
            len(message.get("content") or "") for message in messages or []
        ),
    )
    monkeypatch.setattr(message_tokens, "count_local_tokens", conversation_memory.count_local_tokens)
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
                    None,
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
