"""Contract tests for the seq-on-message design.

Each conversation-history message dict carries its source DB part seq under the
reserved ``_seq`` key (``framework.model_requests.message_seq.SEQ_KEY``) instead of
a parallel ``seq_map`` list. These tests pin the two invariants that make that
design safe:

1. Pruning preserves each retained message's seq with zero remapping — the
   memory manager returns the same dict objects, so ``_seq`` rides along.
2. The reserved key never reaches an LLM request payload — it is stripped at
   the ``create_response`` boundary (and absent from summarizer inputs, which
   are built from ``role``/``content`` only).
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from agentflow_core.agents.agent import Agent
from agentflow_core.agents.conversation_memory import ConversationMemoryManager
from agentflow_core.agents.memory_checkpoint import SummaryRequest
from agentflow_core.llm.memory_config import MemoryConfig
from agentflow_core.model_requests.message_seq import SEQ_KEY, message_seq, strip_seq_keys
from agentflow_core.models.call_overrides import LLMCallOverrides
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.utils.kwargs_utils import build_call_id
from tests.fixtures.agent_chat import model_turn_inputs


def test_strip_seq_keys_removes_reserved_key_only():
    messages = [
        {"role": "user", "content": "hi", SEQ_KEY: 7},
        {"role": "assistant", "content": "hello"},
        {"role": "tool", "tool_call_id": "t1", "name": "x", "content": "{}", SEQ_KEY: 9},
    ]
    stripped = strip_seq_keys(messages)

    assert stripped == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "tool", "tool_call_id": "t1", "name": "x", "content": "{}"},
    ]
    # Original list is untouched (the seq bookkeeping survives for the caller).
    assert [message_seq(m) for m in messages] == [7, None, 9]
    # Messages with no reserved key are passed through by identity (no copy).
    assert stripped[1] is messages[1]


async def test_pruning_preserves_message_seq_with_zero_remap(monkeypatch):
    """A message surviving compaction keeps its ``_seq`` — no remap step."""
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
        ),
        llm_service=SimpleNamespace(
            create_chat_completion=AsyncMock(
                return_value=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="summary"))])
            )
        ),
    )

    survivor_a = {"role": "user", "content": "recent question", SEQ_KEY: 50}
    survivor_b = {"role": "assistant", "content": "recent answer", SEQ_KEY: 51}
    history = [
        {"role": "user", "content": "old 1", SEQ_KEY: 10},
        {"role": "assistant", "content": "old 2", SEQ_KEY: 11},
        survivor_a,
        survivor_b,
    ]

    pruned = await manager.compact_history(
        history,
        request=SummaryRequest(model="openrouter/openai/gpt-5.4"),
        persist_checkpoint=False,
        trigger_reason="test",
    )

    # The retained turns are the same dict objects carrying their source seqs.
    assert survivor_a in pruned
    assert survivor_b in pruned
    assert message_seq(survivor_a) == 50
    assert message_seq(survivor_b) == 51
    # The notice has no DB seq.
    notice = pruned[0]
    assert message_seq(notice) is None


async def test_seq_key_never_reaches_llm_request(monkeypatch):
    """``_seq`` must be stripped from the messages handed to ``create_response``."""
    captured: dict[str, list[dict]] = {}

    async def _fake_create_response(**kwargs):
        captured["messages"] = list(kwargs["messages"])

        async def _stream():
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="ok"))])

        return _stream()

    agent = Agent(name="SeqAgent")
    monkeypatch.setattr(agent.llm_service, "create_response", _fake_create_response)

    context = ExecutionContext(call_id=build_call_id("seq"), conversation_history=[])
    messages = [
        {"role": "user", "content": "earlier", SEQ_KEY: 1},
        {"role": "assistant", "content": "answer", SEQ_KEY: 2},
        {"role": "user", "content": "now", SEQ_KEY: 3},
    ]

    async for _event, _payload in agent.chat(
        **model_turn_inputs(
            agent,
            messages=messages,
            context=context,
            params=LLMCallOverrides(model="openai/gpt-5.4"),
            tools=[],
            system_messages=[],
        )
    ):
        pass

    assert captured["messages"], "create_response must have been called"
    assert all(SEQ_KEY not in m for m in captured["messages"]), (
        "the reserved _seq key must never reach the LLM request payload"
    )
    # The caller-provided history is never mutated by chat().
    assert [message_seq(m) for m in messages] == [1, 2, 3]


def test_summarizer_input_excludes_seq_key():
    """``_format_messages`` reads role/content only, so ``_seq`` cannot leak
    into the summarizer's LLM prompt text."""
    manager = ConversationMemoryManager(config=MemoryConfig(), llm_service=None)
    formatted = manager._format_messages(
        [
            {"role": "user", "content": "question", SEQ_KEY: 4},
            {"role": "assistant", "content": "answer", SEQ_KEY: 5},
        ]
    )
    joined = "\n".join(formatted)
    assert "_seq" not in joined
    assert formatted == ["User: question", "Assistant: answer"]


async def test_checkpoint_coverage_counts_seqs_from_messages():
    """Checkpoint coverage counting reads seqs from the message dicts and
    matches the pre-refactor count over a representative history."""
    counted: dict[str, int] = {}

    async def _get_checkpoint(_conversation_id: str):
        return {
            "summary_text": "prior summary",
            "covered_until_seq": 11,
            "updated_at": "2026-05-07T00:00:00+00:00",
            "keep_messages": 2,
        }

    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=2),
        llm_service=None,
    )

    # _count_messages_covered_by_seq operates on the body seqs extracted from
    # the message dicts: seqs <= covered_until_seq (11) are "covered".
    history = [
        {"role": "user", "content": "u1", SEQ_KEY: 10},
        {"role": "assistant", "content": "a1", SEQ_KEY: 11},
        {"role": "user", "content": "u2", SEQ_KEY: 50},
        {"role": "assistant", "content": "a2", SEQ_KEY: 51},
    ]
    body_seqs = [s for m in history if (s := message_seq(m)) is not None]
    # Every message carries a real DB seq here, so the realness mask is all True.
    counted["covered"] = manager._count_messages_covered_by_seq(body_seqs, [True] * len(body_seqs), 11)
    assert counted["covered"] == 2  # seq 10 and 11 are covered; 50 and 51 are not
