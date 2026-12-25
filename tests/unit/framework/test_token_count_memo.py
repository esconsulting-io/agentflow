"""Contract tests for the content-digest token-count memo.

The pre-dispatch context guard (``Agent._ensure_provider_context_budget``) runs
``count_outbound_context_tokens`` on every stream open — once per tool-loop
iteration, not once per turn. These tests pin the two properties that make that
affordable without changing a single compaction decision:

- **Parity**: a total served from the memo equals the total LiteLLM produces for
  the same assembled request, for every message shape the framework sends.
- **Reuse**: unchanged history re-tokenizes nothing, changed history
  re-tokenizes exactly what changed.

Real LiteLLM counting is used deliberately: the parity claim is about LiteLLM's
own accounting, so a stubbed counter would make the assertion self-fulfilling.
The fixtures are kept small so the encoder load dominates the runtime.
"""

from collections import OrderedDict
from datetime import datetime, timezone
import json
from typing import Any

import pytest

import agentflow_core.agents.conversation_memory as conv_memory
from agentflow_core.agents.conversation_memory import ConversationMemoryManager
from agentflow_core.conversations.eviction_stubs import _build_stub
from agentflow_core.conversations.history_rebuilder import stamp_user_message
from agentflow_core.model_requests.message_seq import SEQ_KEY

ANTHROPIC_MODEL = "anthropic/claude-sonnet-4-6"
OPENAI_MODEL = "openai/gpt-5.4"
DEEPSEEK_MODEL = "openrouter/deepseek/deepseek-v4-pro"

SENT_AT = datetime(2026, 8, 23, 17, 4, 5, tzinfo=timezone.utc)

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "lookup_shipment",
            "description": "Look up a shipment lane by identifier.",
            "parameters": {
                "type": "object",
                "properties": {"identifier": {"type": "string"}, "window_days": {"type": "integer"}},
                "required": ["identifier"],
            },
        },
    }
]


def _stamped_user_message(seq: int) -> dict[str, Any]:
    """A rebuilt user turn carrying the production ``<sent_at/>`` anchor."""
    message = {"role": "user", "content": f"where is lane L{seq:04d}", SEQ_KEY: seq}
    stamp_user_message(message, SENT_AT)
    assert str(message["content"]).startswith("<turn_context>")
    return message


def shape_matrix() -> list[dict[str, Any]]:
    """One message of every shape the outbound history actually contains."""
    return [
        {"role": "user", "content": "plain question with no anchor", SEQ_KEY: 1},
        {"role": "assistant", "content": "plain answer", SEQ_KEY: 2},
        _stamped_user_message(3),
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "toolu_000004",
                    "type": "function",
                    "function": {
                        "name": "lookup_shipment",
                        "arguments": json.dumps({"identifier": "L0042", "window_days": 30}),
                    },
                }
            ],
            "thinking_blocks": [{"type": "thinking", "thinking": "check the lane first", "signature": "sig_4"}],
            "reasoning_content": "check the lane first",
            SEQ_KEY: 4,
        },
        {
            "role": "tool",
            "tool_call_id": "toolu_000004",
            "name": "lookup_shipment",
            # Sized like a real payload: eviction only rewrites results large
            # enough that the stub is a genuine saving.
            "content": json.dumps(
                {
                    "status": "ok",
                    "rows": [
                        {"lane": f"L{index:04d}", "dwell_hours": index, "note": "detention accrued"}
                        for index in range(20)
                    ],
                }
            ),
            SEQ_KEY: 5,
        },
        {
            "role": "tool",
            "tool_call_id": "toolu_000006",
            "name": "lookup_shipment",
            "content": _build_stub("lookup_shipment", "toolu_000006", artifact_ids=["art_9"]),
            SEQ_KEY: 6,
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "toolu_000007",
                    "type": "function",
                    "function": {"name": "lookup_shipment", "arguments": json.dumps({"identifier": "L0100"})},
                }
            ],
            "reasoning_content": "deepseek keeps this field on the wire",
            SEQ_KEY: 7,
        },
    ]


def _old_accounting_total(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, model: str) -> int:
    """The accounting the shipped guard used, recomputed with no memo at all.

    ``sum(per-message) - base * (n - 1) + tools_delta`` — the expression
    ``count_outbound_context_tokens`` has always evaluated, here forced through
    a fresh tokenizer call for every term.
    """
    base = conv_memory._count_message_tokens([], model)
    per_message = [conv_memory._count_message_tokens([message], model) for message in messages]
    total = sum(per_message) - base * (len(messages) - 1) if messages else base
    with_tools = conv_memory.count_local_tokens(model=model, messages=[], tools=tools)
    return total + with_tools - base


@pytest.mark.parametrize("model", [ANTHROPIC_MODEL, OPENAI_MODEL, DEEPSEEK_MODEL])
async def test_memoized_totals_match_fresh_and_bulk_counts_for_every_message_shape(model):
    """Fails when a memo entry is reused for a message that counts differently.

    Covers plain turns, a stamped user turn, an assistant tool-call turn with
    thinking blocks and reasoning content, a tool result, an eviction stub, and
    a DeepSeek tool turn whose raw ``reasoning_content`` stays on the wire.
    """
    messages = shape_matrix()

    warm_manager = ConversationMemoryManager()
    first = await warm_manager.count_outbound_context_tokens(messages, tools=TOOLS, model=model, replay_scope=None)
    second = await warm_manager.count_outbound_context_tokens(
        [dict(message) for message in messages], tools=list(TOOLS), model=model, replay_scope=None
    )
    fresh = await ConversationMemoryManager().count_outbound_context_tokens(
        messages, tools=TOOLS, model=model, replay_scope=None
    )

    assert first == second, "a warm memo changed the total for identical history"
    assert first == fresh, "an empty memo and a warm memo disagreed"
    assert first == _old_accounting_total(messages, TOOLS, model)

    # The accounting exists to reproduce LiteLLM's own single-call total; if it
    # ever drifts, compaction triggers move under the same inputs.
    base = conv_memory._count_message_tokens([], model)
    bulk = conv_memory._count_message_tokens(messages, model)
    tools_delta = conv_memory.count_local_tokens(model=model, messages=[], tools=TOOLS) - base
    assert first == bulk + tools_delta


class TokenizerCallLog:
    """Counts real tokenizer entries, split by which request part they price."""

    def __init__(self):
        self.per_message: list[dict[str, Any]] = []
        self.tools_delta = 0
        self.base = 0

    @property
    def total(self) -> int:
        return len(self.per_message) + self.tools_delta + self.base

    def reset(self) -> None:
        self.per_message.clear()
        self.tools_delta = 0
        self.base = 0


@pytest.fixture
def tokenizer_calls(monkeypatch):
    """Record every ``count_local_tokens`` entry, still counting for real."""
    log = TokenizerCallLog()
    original = conv_memory.count_local_tokens

    def counting(*, model: str, messages: list[dict] | None = None, text: str | None = None, tools=None) -> int:
        if messages:
            assert len(messages) == 1, "history must be priced one message at a time to be memoizable"
            log.per_message.append(messages[0])
        elif tools:
            log.tools_delta += 1
        elif messages is not None:
            log.base += 1
        return original(model=model, messages=messages, text=text, tools=tools)

    monkeypatch.setattr(conv_memory, "count_local_tokens", counting)
    monkeypatch.setattr("agentflow_core.message_tokens.count_local_tokens", counting)
    return log


async def test_second_guard_pass_over_unchanged_history_tokenizes_nothing(tokenizer_calls):
    """Fails when the guard re-tokenizes a tool result or tool-call turn.

    This is the regression the whole change exists to prevent: before the
    digest key, every message outside ``{role, content, _seq}`` re-tokenized on
    every stream open, and the tools-schema delta was recomputed every time.
    """
    messages = shape_matrix()
    manager = ConversationMemoryManager()

    first = await manager.count_outbound_context_tokens(messages, tools=TOOLS, model=ANTHROPIC_MODEL, replay_scope=None)
    assert len(tokenizer_calls.per_message) == len(messages)
    assert tokenizer_calls.tools_delta == 1
    assert tokenizer_calls.base == 1

    tokenizer_calls.reset()
    rebuilt = [dict(message) for message in messages]
    second = await manager.count_outbound_context_tokens(
        rebuilt, tools=list(TOOLS), model=ANTHROPIC_MODEL, replay_scope=None
    )
    assert tokenizer_calls.total == 0, "warm guard pass re-entered the tokenizer"
    assert second == first

    tokenizer_calls.reset()
    grown = [*rebuilt, {"role": "user", "content": "one more turn", SEQ_KEY: 8}]
    third = await manager.count_outbound_context_tokens(
        grown, tools=list(TOOLS), model=ANTHROPIC_MODEL, replay_scope=None
    )
    assert [message[SEQ_KEY] for message in tokenizer_calls.per_message] == [8]
    assert tokenizer_calls.total == 1
    assert third > second


async def test_changing_one_message_recounts_only_that_message(tokenizer_calls):
    """Fails when a mutated counted form keeps serving its stale token count.

    Eviction rewrites a tool result into a short stub. The guard must price the
    stub, not the payload it replaced, or the freed context stays "spent".
    """
    messages = shape_matrix()
    manager = ConversationMemoryManager()
    before = await manager.count_outbound_context_tokens(
        messages, tools=TOOLS, model=ANTHROPIC_MODEL, replay_scope=None
    )

    evicted = [dict(message) for message in messages]
    evicted[4] = {**evicted[4], "content": _build_stub("lookup_shipment", "toolu_000004")}

    tokenizer_calls.reset()
    after = await manager.count_outbound_context_tokens(evicted, tools=TOOLS, model=ANTHROPIC_MODEL, replay_scope=None)
    assert [message[SEQ_KEY] for message in tokenizer_calls.per_message] == [5]
    assert tokenizer_calls.total == 1
    assert after < before
    assert after == await ConversationMemoryManager().count_outbound_context_tokens(
        evicted, tools=TOOLS, model=ANTHROPIC_MODEL, replay_scope=None
    )


async def test_memo_eviction_keeps_totals_exact():
    """Fails when the bounded memo either grows without limit or corrupts totals."""
    manager = ConversationMemoryManager()
    manager.MAX_TOKEN_MEMO_ENTRIES = 4
    conversations = [
        [{"role": "user", "content": f"turn {index}-{offset}", SEQ_KEY: index * 10 + offset} for offset in range(6)]
        for index in range(3)
    ]

    for _ in range(2):
        for messages in conversations:
            total = await manager.count_outbound_context_tokens(
                messages, tools=None, model=ANTHROPIC_MODEL, replay_scope=None
            )
            expected = await ConversationMemoryManager().count_outbound_context_tokens(
                messages, tools=None, model=ANTHROPIC_MODEL, replay_scope=None
            )
            assert total == expected
            assert len(manager._token_count_memo) <= manager.MAX_TOKEN_MEMO_ENTRIES

    assert len(manager._token_count_memo) == manager.MAX_TOKEN_MEMO_ENTRIES
    assert isinstance(manager._token_count_memo, OrderedDict)


async def test_the_memo_is_scoped_to_the_exact_model() -> None:
    """Fails when one model's count is served for another.

    The key is ``(model, digest of the counted form)``. Two providers tokenize
    the same bytes differently, and the counted form itself is
    provider-specific -- an Anthropic thinking turn renders countable blocks
    that an OpenAI turn does not -- so a memo shared across models would price
    a request against the wrong tokenizer and move compaction decisions.
    """
    manager = ConversationMemoryManager()
    messages = shape_matrix()

    anthropic_total = await manager.count_outbound_context_tokens(
        messages, tools=TOOLS, model=ANTHROPIC_MODEL, replay_scope=None
    )
    openai_total = await manager.count_outbound_context_tokens(
        messages, tools=TOOLS, model=OPENAI_MODEL, replay_scope=None
    )

    assert anthropic_total != openai_total
    assert openai_total == await ConversationMemoryManager().count_outbound_context_tokens(
        messages, tools=TOOLS, model=OPENAI_MODEL, replay_scope=None
    )
    assert {model for model, _digest in manager._token_count_memo} == {ANTHROPIC_MODEL, OPENAI_MODEL}


@pytest.mark.parametrize(
    ("model", "block"),
    [
        (
            "bedrock/anthropic.claude-sonnet-5-5",
            {"type": "thinking", "thinking": "replayed context " * 1500, "signature": "opaque-sig"},
        ),
        (
            "openrouter/anthropic/claude-sonnet-4.6",
            {"type": "reasoning.encrypted", "data": "replayed context " * 1500, "format": "anthropic-claude-v1"},
        ),
    ],
)
async def test_native_replay_tokens_evict_oversized_tool_turn_and_recount_warm_memo(model, block, monkeypatch):
    import copy

    import litellm

    from agentflow_core.agents.memory_checkpoint import SummaryRequest
    from agentflow_core.conversations.history_rebuilder import build_sub_agent_scoped_history
    from agentflow_core.llm.memory_config import MemoryConfig
    from agentflow_core.llm.reasoning import ReasoningReplayScope, reasoning_provenance
    from agentflow_core.llm.usage_helpers import count_local_tokens
    from tests.unit.framework.test_conversation_memory_compaction import _FakeLLMService
    from tests.unit.framework.test_sub_agent_scoped_history_rebuild import (
        _tool_request_part,
        _tool_response_part,
        _user_part,
    )

    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object", "properties": {}}}}]
    provenance = reasoning_provenance(model=model, provider_account="billing-scope-a", tools=tools)
    scope = ReasoningReplayScope(model, "billing-scope-a", provenance["tools_digest"])
    monkeypatch.setattr(litellm, "disable_hf_tokenizer_download", True)
    request = _tool_request_part(2, call_id="call-replay", tool_name="lookup", args={})
    parts = [
        _user_part(1, "Look it up."),
        request,
        _tool_response_part(3, call_id="call-replay", tool_name="lookup", output={"found": True}),
        _user_part(4, "Continue."),
    ]
    summarizer = _FakeLLMService()
    manager = ConversationMemoryManager(config=MemoryConfig(keep_messages=1), llm_service=summarizer)
    messages = build_sub_agent_scoped_history(parts)
    before = await manager.count_outbound_context_tokens(messages, tools=tools, model=model, replay_scope=scope)
    request.extra_metadata["reasoning_artifact"] = {"provenance": provenance, "thinking_blocks": [block]}
    messages = build_sub_agent_scoped_history(parts)
    saved = copy.deepcopy(messages)
    after = await manager.count_outbound_context_tokens(messages, tools=tools, model=model, replay_scope=scope)
    assert before < 1024 < after
    assert after == await ConversationMemoryManager().count_outbound_context_tokens(
        messages, tools=tools, model=model, replay_scope=scope
    )
    assert count_local_tokens(model=model, messages=messages) > 1024
    # H compacts old turns into a handoff; it no longer drops a recent-tail slice.
    tail = await manager.compact_history(
        messages,
        request=SummaryRequest(model=model),
        conversation_id=None,
        persist_checkpoint=False,
        trigger_reason="token_budget",
    )
    assert tail[-1] == messages[-1]
    assert not [message for message in tail if message["role"] in {"assistant", "tool"}]
    assert len(summarizer.prompts) == 1
    assert await manager.count_outbound_context_tokens(tail, tools=tools, model=model, replay_scope=scope) < 1024
    assert messages == saved, "Sizing and compaction cannot rewrite persisted replay blocks"

    request.extra_metadata["reasoning_artifact"]["provenance"] = {**provenance, "account": "billing-scope-b"}
    switched = build_sub_agent_scoped_history(parts)
    assert await manager.count_outbound_context_tokens(switched, tools=tools, model=model, replay_scope=scope) == before
