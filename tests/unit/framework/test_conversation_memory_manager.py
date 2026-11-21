from copy import deepcopy
import json
import types
from unittest.mock import AsyncMock

import pytest

from framework.agents import conversation_memory as conversation_memory_module
from framework.agents.conversation_memory import (
    HISTORY_GAP_RETRIEVAL_DIRECTIVE,
    ConversationMemoryManager,
    HistoryBudgetExceeded,
    MemoryCheckpoint,
    MemoryConfig,
    build_memory_checkpoint_fingerprint,
    is_memory_checkpoint_compatible,
)
from framework.agents.message_seq import SEQ_KEY
from framework.agents.trace_phases import TracePhaseRecorder
from framework.llm.reasoning import (
    ReasoningConfig,
    background_reasoning_for_model,
)
from framework.models.executable import ExecutionContext
from framework.prompts.system_context import conversation_summary_event
from framework.services.conversation_service import ConversationService
from framework.utils.async_tasks import drain_background_tasks


@pytest.fixture(autouse=True)
def _summary_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """History summaries resolve their model through the tenant waterfall; these tests pin its result."""
    monkeypatch.setattr(
        conversation_memory_module.ConversationMemoryManager,
        "_resolve_summary_model",
        staticmethod(AsyncMock(return_value="openai/gpt-5.4")),
    )


class _FakeLLMService:
    def __init__(self):
        self.prompts: list[str] = []
        self.reasoning_configs: list[ReasoningConfig | None] = []

    async def create_chat_completion(
        self,
        *,
        messages,
        model,  # noqa: ARG002
        stream,  # noqa: ARG002
        max_tokens,  # noqa: ARG002
        reasoning=None,  # noqa: ARG002
        context=None,  # noqa: ARG002
    ):
        prompt = messages[0]["content"]
        self.prompts.append(prompt)
        self.reasoning_configs.append(reasoning)
        summary_text = f"summary-{len(self.prompts)}"
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=summary_text))]
        )


class _LongSummaryLLMService:
    """Returns chunk summaries big enough that their join overflows the reduce.

    The real summarizer is capped by ``summary_max_tokens`` per chunk, so N
    chunks produce up to N times that in text — which the single reduce step
    then has to read in one prompt.
    """

    def __init__(self, summary_chars: int):
        self.prompts: list[str] = []
        self._summary_chars = summary_chars

    async def create_chat_completion(
        self,
        *,
        messages,
        model,  # noqa: ARG002
        stream,  # noqa: ARG002
        max_tokens,  # noqa: ARG002
        reasoning=None,  # noqa: ARG002
        context=None,  # noqa: ARG002
    ):
        self.prompts.append(messages[0]["content"])
        summary_text = f"s{len(self.prompts)}" + "x" * self._summary_chars
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=summary_text))]
        )


class _FailingLLMService:
    async def create_chat_completion(
        self,
        *,
        messages,  # noqa: ARG002
        model,  # noqa: ARG002
        stream,  # noqa: ARG002
        max_tokens,  # noqa: ARG002
        reasoning=None,  # noqa: ARG002  # noqa: ARG002
        context=None,  # noqa: ARG002
    ):
        raise RuntimeError("simulated llm failure")


class _WhitespaceLLMService:
    async def create_chat_completion(
        self,
        *,
        messages,  # noqa: ARG002
        model,  # noqa: ARG002
        stream,  # noqa: ARG002
        max_tokens,  # noqa: ARG002
        reasoning=None,  # noqa: ARG002
        context=None,  # noqa: ARG002
    ):
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="   "))])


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


def _history(*pairs: tuple[str, str]) -> list[dict]:
    """Build history with a system message + role/content pairs, ``_seq`` stamped."""
    result: list[dict] = [{"role": "system", "content": "system prompt"}]
    for role, content in pairs:
        result.append({"role": role, "content": content})
    return _stamp_seqs(result)


def _history_with_seqs(history: list[dict], seqs: list[int | None]) -> list[dict]:
    """Stamp explicit per-message seqs (``None`` omits the key)."""
    for msg, seq in zip(history, seqs, strict=True):
        if isinstance(seq, int):
            msg[SEQ_KEY] = seq
        else:
            msg.pop(SEQ_KEY, None)
    return history


def _assert_conversation_summary_event(message: dict) -> None:
    role = getattr(message.get("role"), "value", message.get("role"))
    assert role == "user"
    assert "<system_events>" in message["content"]
    assert "<conversation_summary>" in message["content"]


def _assert_history_gap_notice(content: str) -> None:
    assert HISTORY_GAP_RETRIEVAL_DIRECTIVE in content


@pytest.mark.asyncio
async def test_compaction_notice_is_hidden_system_event(monkeypatch):
    captured: dict = {}

    async def _add_system_event_part(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(ConversationService, "add_system_event_part", staticmethod(_add_system_event_part))

    await ConversationMemoryManager._write_compaction_context("conv_hidden_summary", 42, 7)

    assert captured["conversation_id"] == "conv_hidden_summary"
    assert captured["part_id"] == "ctx_compaction_conv_hidden_summary_42"
    assert "<system_events>" in captured["content"]
    assert "<history_compacted>" in captured["content"]
    assert captured["extra_metadata"]["covered_until_seq"] == 42
    assert captured["extra_metadata"]["compacted_count"] == 7
    assert captured["extra_metadata"]["show_in_timeline"] is False
    assert captured["extra_metadata"]["summary_storage"] == "conversation.metadata.llm_memory_checkpoint.summary_text"
    # ``show_in_history=False`` means no model ever reads this body: it must be
    # a bookkeeping marker, not model-directed guidance nobody sees.
    assert "History summary checkpoint recorded." in captured["content"]
    assert "summarized to manage context length" not in captured["content"]
    assert HISTORY_GAP_RETRIEVAL_DIRECTIVE not in captured["content"]


@pytest.mark.asyncio
async def test_memory_checkpoint_is_persisted_and_reused(monkeypatch):
    checkpoint_store: dict[str, dict] = {}

    async def _get_checkpoint(conversation_id: str):
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        current = checkpoint_store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        checkpoint_store[conversation_id] = checkpoint
        return True

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
        ),
        llm_service=llm,
    )

    conv_id = "conv_checkpoint_reuse"
    history_v1 = _history(
        ("user", "u1"),
        ("assistant", "a1"),
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
    )

    pruned_v1 = await manager.manage_conversation_history(
        history_v1,
        conversation_id=conv_id,
        summarize_even_if_under_limit=True,
    )
    assert len(llm.prompts) == 1
    _assert_conversation_summary_event(pruned_v1[1])
    assert checkpoint_store[conv_id]["covered_until_seq"] == 3
    assert llm.reasoning_configs == [background_reasoning_for_model("openai/gpt-5.4")]

    # Same history should reuse checkpoint without another summarize call.
    pruned_v1_repeat = await manager.manage_conversation_history(
        history_v1,
        conversation_id=conv_id,
        summarize_even_if_under_limit=True,
    )
    assert len(llm.prompts) == 1
    assert pruned_v1_repeat[1]["content"] == pruned_v1[1]["content"]

    # Extend history so checkpoint is stale — the manager returns immediately
    # with the existing (stale) summary and schedules a background update.
    history_v2 = _history(
        ("user", "u1"),
        ("assistant", "a1"),
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
        ("assistant", "a3"),
        ("user", "u4"),
    )
    pruned_v2 = await manager.manage_conversation_history(
        history_v2,
        conversation_id=conv_id,
        summarize_even_if_under_limit=True,
    )
    # No synchronous LLM call — stale checkpoint is reused immediately,
    # and incremental update runs in the background.
    assert len(llm.prompts) == 1
    _assert_conversation_summary_event(pruned_v2[1])
    # Let the background task finish so it doesn't leak.
    import asyncio

    await asyncio.sleep(0.1)


@pytest.mark.asyncio
async def test_manage_conversation_history_traces_compaction_subphases(monkeypatch):
    checkpoint_store: dict[str, dict] = {}

    async def _get_checkpoint(conversation_id: str):
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        current = checkpoint_store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        checkpoint_store[conversation_id] = checkpoint
        return True

    async def _add_system_event_part(**_kwargs):
        return None

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))
    monkeypatch.setattr(ConversationService, "add_system_event_part", staticmethod(_add_system_event_part))

    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=2),
        llm_service=_FakeLLMService(),
    )
    context = ExecutionContext(call_id="call_1", root_call_id="call_1", conversation_id="conv_trace")
    recorder = TracePhaseRecorder(context)
    parent_call_id = "call_1:phase:1:manage_conversation_history"

    await manager.manage_conversation_history(
        _history(
            ("user", "u1"),
            ("assistant", "a1"),
            ("user", "u2"),
            ("assistant", "a2"),
            ("user", "u3"),
        ),
        conversation_id="conv_trace",
        summarize_even_if_under_limit=True,
        trace_recorder=recorder,
        trace_parent_call_id=parent_call_id,
    )

    phase_names = {
        event.metadata.additional_data["phase_name"]
        for event in recorder.events
        if event.metadata.additional_data.get("trace_phase") is True
    }
    assert {
        "load_memory_checkpoint",
        "summarize_conversation_history",
        "persist_memory_checkpoint",
        "record_memory_compaction_event",
    } <= phase_names
    assert {event.parent_call_id for event in recorder.events} == {parent_call_id}


@pytest.mark.asyncio
async def test_force_refresh_summary_rebuilds_checkpoint(monkeypatch):
    checkpoint_store: dict[str, dict] = {}

    async def _get_checkpoint(conversation_id: str):
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        current = checkpoint_store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        checkpoint_store[conversation_id] = checkpoint
        return True

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
        ),
        llm_service=llm,
    )
    conv_id = "conv_force_refresh"
    history = _history(
        ("user", "u1"),
        ("assistant", "a1"),
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
    )
    await manager.manage_conversation_history(
        history,
        conversation_id=conv_id,
        summarize_even_if_under_limit=True,
    )
    assert len(llm.prompts) == 1

    await manager.manage_conversation_history(
        history,
        conversation_id=conv_id,
        force_refresh_summary=True,
    )
    assert len(llm.prompts) == 2
    assert "Existing summary:" not in llm.prompts[1]


@pytest.mark.asyncio
async def test_explicit_summary_under_threshold_reuses_checkpoint(monkeypatch):
    checkpoint_store: dict[str, dict] = {}

    async def _get_checkpoint(conversation_id: str):
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        current = checkpoint_store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        checkpoint_store[conversation_id] = checkpoint
        return True

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
        ),
        llm_service=llm,
    )
    conv_id = "conv_manual_under_limit"
    history = _history(
        ("user", "u1"),
        ("assistant", "a1"),
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
    )

    untouched = await manager.manage_conversation_history(
        history,
        conversation_id=conv_id,
    )
    assert untouched == history
    assert llm.prompts == []

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id=conv_id,
        summarize_even_if_under_limit=True,
    )
    assert len(llm.prompts) == 1
    _assert_conversation_summary_event(pruned[1])
    assert checkpoint_store[conv_id]["covered_until_seq"] == 3

    reused = await manager.manage_conversation_history(
        history,
        conversation_id=conv_id,
        summarize_even_if_under_limit=True,
    )
    assert len(llm.prompts) == 1
    assert reused[1]["content"] == pruned[1]["content"]


@pytest.mark.asyncio
async def test_explicit_summary_waits_for_stale_checkpoint_refresh(monkeypatch):
    checkpoint_store: dict[str, dict] = {
        "conv_manual_stale": {
            "summary_text": "prior summary",
            "covered_until_seq": 3,
            "keep_messages": 2,
            "summary_model": "openai/gpt-5.4-mini",
            "fingerprint": build_memory_checkpoint_fingerprint(
                keep_messages=2, summary_model="openai/gpt-5.4"
            ).model_dump(),
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
    }

    async def _get_checkpoint(conversation_id: str):
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        current = checkpoint_store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        checkpoint_store[conversation_id] = checkpoint
        return True

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
        ),
        llm_service=llm,
    )
    history = _history(
        ("user", "u1"),
        ("assistant", "a1"),
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
        ("assistant", "a3"),
        ("user", "u4"),
    )

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_manual_stale",
        summarize_even_if_under_limit=True,
        allow_background_checkpoint_refresh=False,
    )

    assert len(llm.prompts) == 1
    assert "Existing summary:\nprior summary" in llm.prompts[0]
    assert "User: u3" in llm.prompts[0]
    assert "User: u1" not in llm.prompts[0]
    _assert_conversation_summary_event(pruned[1])
    assert checkpoint_store["conv_manual_stale"]["summary_text"] == "summary-1"
    assert checkpoint_store["conv_manual_stale"]["covered_until_seq"] == 5


@pytest.mark.asyncio
async def test_checkpoint_io_is_skipped_without_seqs(monkeypatch):
    """Without any message ``_seq``, checkpoint is neither loaded nor persisted."""

    async def _unexpected_get(_conversation_id: str):
        raise AssertionError("checkpoint load should not run without seqs")

    async def _unexpected_compare_and_set(_cid: str, _cp: dict, _ea: str | None):
        raise AssertionError("checkpoint save should not run without seqs")

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_unexpected_get))
    monkeypatch.setattr(
        ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_unexpected_compare_and_set)
    )

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
        ),
        llm_service=llm,
    )

    # No ``_seq`` stamped — history carries no durable DB seqs.
    history = [{"role": "system", "content": "system prompt"}]
    for role, content in [("user", "u1"), ("assistant", "a1"), ("user", "u2"), ("assistant", "a2"), ("user", "u3")]:
        history.append({"role": role, "content": content})
    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_no_seq",
        summarize_even_if_under_limit=True,
    )
    assert len(llm.prompts) == 1
    _assert_conversation_summary_event(pruned[1])


@pytest.mark.asyncio
async def test_summarization_failure_falls_back_to_recent_messages(monkeypatch):
    async def _get_checkpoint(_conversation_id: str) -> None:
        return None

    async def _unexpected_compare_and_set(_cid: str, _cp: dict, _ea: str | None):
        raise AssertionError("checkpoint save should not run when summarization fails")

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(
        ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_unexpected_compare_and_set)
    )

    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
        ),
        llm_service=_FailingLLMService(),
    )
    history = _history(
        ("user", "u1"),
        ("assistant", "a1"),
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
    )

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_summary_failure",
        summarize_even_if_under_limit=True,
    )

    # On summarization failure the manager inserts a system notice explaining
    # that earlier messages were dropped, followed by the recent tail.
    assert len(pruned) == 4
    assert pruned[0] == {"role": "system", "content": "system prompt"}
    assert "Some earlier messages in this chat could not be summarized" in pruned[1]["content"]
    assert "dropped from the current context" in pruned[1]["content"]
    _assert_history_gap_notice(pruned[1]["content"])
    assert pruned[2]["content"] == "a2"
    assert pruned[3]["content"] == "u3"


@pytest.mark.asyncio
async def test_blank_summary_is_a_visible_retrieval_gap_not_silent_history_loss(monkeypatch):
    async def _get_checkpoint(_conversation_id: str) -> None:
        return None

    monkeypatch.setattr(
        ConversationService,
        "get_memory_checkpoint",
        staticmethod(_get_checkpoint),
    )

    async def _unexpected_compare_and_set(_cid: str, _cp: dict, _ea: str | None):
        raise AssertionError("checkpoint save should not run for a blank summary")

    monkeypatch.setattr(
        ConversationService,
        "compare_and_set_memory_checkpoint",
        staticmethod(_unexpected_compare_and_set),
    )
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=2),
        llm_service=_WhitespaceLLMService(),
    )

    pruned = await manager.manage_conversation_history(
        _history(
            ("user", "u1"),
            ("assistant", "a1"),
            ("user", "u2"),
            ("assistant", "a2"),
            ("user", "u3"),
        ),
        conversation_id="conv_blank_summary",
        summarize_even_if_under_limit=True,
    )

    assert len(pruned) == 4
    assert "could not be summarized" in pruned[1]["content"]
    _assert_history_gap_notice(pruned[1]["content"])
    assert [message["content"] for message in pruned[2:]] == ["a2", "u3"]


@pytest.mark.asyncio
async def test_no_summarizer_drop_notice_directs_retrieval_before_answering(monkeypatch):
    async def _unexpected_get_checkpoint(_conversation_id: str) -> None:
        # If this guard trips, the llm_service=None branch touched checkpoint state before returning.
        raise AssertionError("checkpoint load should not run when llm_service is None")

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_unexpected_get_checkpoint))

    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
        ),
        llm_service=None,
    )
    history = _history(
        ("user", "u1"),
        ("assistant", "a1"),
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
    )

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_no_summarizer",
        summarize_even_if_under_limit=True,
    )

    assert len(pruned) == 4
    assert pruned[0] == {"role": "system", "content": "system prompt"}
    assert not any("<conversation_summary>" in (m.get("content") or "") for m in pruned)
    assert "Some earlier messages in this chat were dropped from the current context" in pruned[1]["content"]
    assert "summarization is not available" in pruned[1]["content"]
    _assert_history_gap_notice(pruned[1]["content"])
    assert pruned[2]["content"] == "a2"
    assert pruned[3]["content"] == "u3"


@pytest.mark.asyncio
async def test_system_event_messages_in_body_get_summarized_with_chronological_flow():
    """System_event messages (durable user-role with <system_events>) stay in
    chronological order. When they fall in the summarized prefix the
    incremental summary absorbs them (the prior summary's text goes into
    the new summary's input), then the new summary replaces the prefix.

    This is the expected chronological-order behavior: only the FIRST
    system message at index 0 anchors; everything else flows naturally.
    """
    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
        ),
        llm_service=llm,
    )
    system_event = {
        "role": "user",
        "content": "<system_events>\n<conversation_summary>\nprior summary\n</conversation_summary>\n</system_events>",
    }
    history = _history(
        ("user", "u1"),
        ("assistant", "a1"),
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
    )
    history.insert(1, system_event)

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_summary_event_role",
        summarize_even_if_under_limit=True,
    )

    # Anchored system prompt at index 0, summary at index 1 (replacing the
    # absorbed prefix), recent tail follows.
    assert pruned[0]["content"] == "system prompt"
    _assert_conversation_summary_event(pruned[1])
    # Summary input includes the body messages chronologically.
    assert "User: u1" in llm.prompts[0]


@pytest.mark.asyncio
async def test_missing_seq_values_still_allow_checkpoint_reuse(monkeypatch):
    checkpoint_store: dict[str, dict] = {}

    async def _get_checkpoint(conversation_id: str):
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        current = checkpoint_store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        checkpoint_store[conversation_id] = checkpoint
        return True

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
        ),
        llm_service=llm,
    )
    conv_id = "conv_missing_seq"
    history = [{"role": "system", "content": "system prompt"}]
    for role, content in [("user", "u1"), ("assistant", "a1"), ("user", "u2"), ("assistant", "a2"), ("user", "u3")]:
        history.append({"role": role, "content": content})
    # No ``_seq`` stamped — every message lacks a durable DB seq.

    pruned_first = await manager.manage_conversation_history(
        history,
        conversation_id=conv_id,
        summarize_even_if_under_limit=True,
    )
    assert len(llm.prompts) == 1
    assert conv_id not in checkpoint_store

    pruned_second = await manager.manage_conversation_history(
        history,
        conversation_id=conv_id,
        summarize_even_if_under_limit=True,
    )
    assert len(llm.prompts) == 2
    assert pruned_second[1]["content"] != pruned_first[1]["content"]


@pytest.mark.asyncio
async def test_system_seq_advances_synthetic_seq_fallback(monkeypatch):
    checkpoint_store: dict[str, dict] = {}

    async def _get_checkpoint(conversation_id: str):
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        current = checkpoint_store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        checkpoint_store[conversation_id] = checkpoint
        return True

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
        ),
        llm_service=llm,
    )
    conv_id = "conv_system_seq_fallback"
    history = _history_with_seqs(
        [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "u1"},
            {"role": "system", "content": "persisted system note"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a2"},
        ],
        [None, 1, 50, None, 51, 52],
    )

    await manager.manage_conversation_history(
        history,
        conversation_id=conv_id,
        summarize_even_if_under_limit=True,
    )

    assert len(llm.prompts) == 1
    assert conv_id not in checkpoint_store


@pytest.mark.asyncio
async def test_system_seq_boundary_persists_when_real(monkeypatch):
    checkpoint_store: dict[str, dict] = {}

    async def _get_checkpoint(conversation_id: str):
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        current = checkpoint_store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        checkpoint_store[conversation_id] = checkpoint
        return True

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=3,
        ),
        llm_service=llm,
    )
    conv_id = "conv_system_seq_real_boundary"
    history = _history_with_seqs(
        [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "u1"},
            {"role": "system", "content": "persisted system note"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a2"},
        ],
        [None, 1, 50, None, 51, 52],
    )

    await manager.manage_conversation_history(
        history,
        conversation_id=conv_id,
        summarize_even_if_under_limit=True,
    )

    assert len(llm.prompts) == 1
    assert checkpoint_store[conv_id]["covered_until_seq"] == 50


@pytest.mark.asyncio
async def test_oversized_checkpoint_summary_is_compacted(monkeypatch):
    checkpoint_store: dict[str, dict] = {}

    async def _get_checkpoint(conversation_id: str):
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        current = checkpoint_store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        checkpoint_store[conversation_id] = checkpoint
        return True

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
        ),
        llm_service=llm,
    )
    conv_id = "conv_compact_summary"
    checkpoint_store[conv_id] = {
        "summary_text": "x" * 13_000,
        "covered_until_seq": 3,
        "keep_messages": 2,
        "summary_model": "openai/gpt-5.4-mini",
        "fingerprint": build_memory_checkpoint_fingerprint(
            keep_messages=2, summary_model="openai/gpt-5.4"
        ).model_dump(),
        "updated_at": "2026-01-01T00:00:00+00:00",
    }

    # History has 5 messages. With max=4 / target=2,
    # the recent count is 2, so target_covered_count = 3.
    # The seeded checkpoint has covered_until_seq=3 which covers exactly 3
    # messages (seqs 1, 2, 3), matching target_covered_count.
    # Because the checkpoint is current, the manager returns the existing
    # summary directly — no LLM call is made (even though it's oversized).
    history = _history(
        ("user", "u1"),
        ("assistant", "a1"),
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
    )
    scheduled: list[bool] = []
    pruned = await manager.manage_conversation_history(
        history,
        conversation_id=conv_id,
        summarize_even_if_under_limit=True,
        on_background_summarization_scheduled=lambda: scheduled.append(True),
    )

    assert len(llm.prompts) == 0
    assert "x" * 100 in pruned[1]["content"]
    assert checkpoint_store[conv_id]["summary_text"] == "x" * 13_000
    assert scheduled == [], "a current checkpoint must not claim a background schedule"


@pytest.mark.asyncio
async def test_checkpoint_persist_retries_after_compare_miss(monkeypatch):
    checkpoint_store: dict[str, dict] = {
        "conv_retry": {
            "summary_text": "initial",
            "covered_until_seq": 2,
            "keep_messages": 2,
            "summary_model": "openai/gpt-5.4-mini",
            "fingerprint": build_memory_checkpoint_fingerprint(
                keep_messages=2, summary_model="openai/gpt-5.4"
            ).model_dump(),
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
    }
    cas_calls = {"count": 0}

    async def _get_checkpoint(conversation_id: str, _scope_key: str):
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(
        *,
        conversation_id: str,
        scope_key: str,
        checkpoint: dict,
        expected_updated_at: str | None,
    ):
        cas_calls["count"] += 1
        if cas_calls["count"] == 1:
            checkpoint_store[conversation_id] = {
                **checkpoint_store[conversation_id],
                "summary_text": "concurrent",
                "covered_until_seq": 3,
                "updated_at": "2026-01-01T00:00:01+00:00",
            }
            return False
        current = checkpoint_store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        checkpoint_store[conversation_id] = checkpoint
        return True

    monkeypatch.setattr(ConversationService, "get_scoped_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(
        ConversationService,
        "compare_and_set_scoped_memory_checkpoint",
        staticmethod(_compare_and_set),
    )

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
        ),
        llm_service=llm,
    )

    history = _history(
        ("user", "u1"),
        ("assistant", "a1"),
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
        ("assistant", "a3"),
        ("user", "u4"),
    )

    from framework.utils.async_tasks import _background_tasks

    tasks_before = set(_background_tasks)

    await manager.manage_conversation_history(
        history,
        conversation_id="conv_retry",
        checkpoint_scope_key="test-scope",
        summarize_even_if_under_limit=True,
    )

    for task in list(_background_tasks - tasks_before):
        await task

    assert cas_calls["count"] >= 2
    assert checkpoint_store["conv_retry"]["covered_until_seq"] == 5


@pytest.mark.asyncio
async def test_checkpoint_cas_retry_does_not_accept_incompatible_winner(monkeypatch):
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=2),
        llm_service=_FakeLLMService(),
    )
    previous = manager._build_checkpoint(
        summary_text="initial", covered_until_seq=4, summary_model="openai/gpt-5.4", summarized_images=[]
    )
    candidate = manager._build_checkpoint(
        summary_text="updated", covered_until_seq=5, summary_model="openai/gpt-5.4", summarized_images=[]
    )
    incompatible = previous.model_copy(update={"covered_until_seq": 5})
    incompatible.fingerprint = incompatible.fingerprint.model_copy(update={"prompt_version": "old"})
    checkpoint_store = {"conv_cas_fingerprint": incompatible.model_dump()}
    cas_calls = 0

    async def _get_checkpoint(_conversation_id: str):
        return checkpoint_store

    async def _compare_and_set(*, checkpoint: dict, expected_updated_at: str | None, **_kwargs):
        nonlocal cas_calls
        cas_calls += 1
        if cas_calls == 1:
            return False
        checkpoint_store.clear()
        checkpoint_store.update(checkpoint)
        return True

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))

    assert (
        await manager._persist_checkpoint(
            conversation_id="conv_cas_fingerprint",
            checkpoint=candidate,
            previous=previous,
            compacted_count=1,
        )
        is True
    )
    assert cas_calls == 2


def test_count_messages_covered_by_seq_is_positional_over_real_seqs():
    # All-real, monotonic: every message up to and including the last real seq
    # within coverage is covered (positional).
    seqs = [10, 11, 12, 13]
    is_real = [True, True, True, True]
    assert ConversationMemoryManager._count_messages_covered_by_seq(seqs, is_real, 11) == 2


def test_count_messages_covered_by_seq_ignores_synthetic_seq_collision():
    # A synthetic ordering seq (is_real False) that numerically collides with a
    # later real seq must NOT be compared against the checkpoint boundary. Here
    # index 2 carries synthetic seq 3 colliding with index 3's real seq 3.
    seqs = [1, 2, 3, 3, 4]
    is_real = [True, True, False, True, True]
    # Coverage boundary = real seq 2 → positional count includes idx 0 and 1.
    assert ConversationMemoryManager._count_messages_covered_by_seq(seqs, is_real, 2) == 2
    # Coverage boundary = real seq 3 → last covered real is idx 3; the synthetic
    # at idx 2 (chronologically before it) is included positionally → count 4.
    assert ConversationMemoryManager._count_messages_covered_by_seq(seqs, is_real, 3) == 4


def test_count_messages_covered_by_seq_negative_is_zero():
    assert ConversationMemoryManager._count_messages_covered_by_seq([1, 2], [True, True], -1) == 0


@pytest.mark.asyncio
async def test_conversation_lock_entries_are_cleaned_after_manage(monkeypatch):
    checkpoint_store: dict[str, dict] = {}

    async def _get_checkpoint(conversation_id: str):
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        current = checkpoint_store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        checkpoint_store[conversation_id] = checkpoint
        return True

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            keep_messages=2,
        ),
        llm_service=llm,
    )

    history = _history(
        ("user", "u1"),
        ("assistant", "a1"),
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
    )
    conv_id = "conv_lock_cleanup"
    await manager.manage_conversation_history(
        history,
        conversation_id=conv_id,
    )

    assert conv_id not in manager._conversation_locks


@pytest.mark.asyncio
async def test_conversation_lock_is_not_replaced_while_held() -> None:
    manager = ConversationMemoryManager(config=MemoryConfig(), llm_service=_FakeLLMService())
    held = manager._get_conversation_lock("active-conversation")
    await held.acquire()
    try:
        retained = [manager._get_conversation_lock(f"other-{index}") for index in range(5_001)]
        assert retained
        assert manager._get_conversation_lock("active-conversation") is held
    finally:
        held.release()


@pytest.mark.asyncio
async def test_summarizer_chunks_complete_turns_and_reduces_once(monkeypatch):
    """Summarizer requests fit its own window and never split tool turns."""
    manager = ConversationMemoryManager(
        config=MemoryConfig(summary_max_tokens=200),
        llm_service=_FakeLLMService(),
    )
    monkeypatch.setattr(conversation_memory_module, "get_model_context_window", lambda _model: 3_000)
    monkeypatch.setattr(
        conversation_memory_module,
        "_count_message_tokens",
        lambda messages, _model: sum(len(message.get("content", "")) for message in messages),
    )

    messages = [
        {"role": "user", "content": "u" * 550},
        {
            "role": "assistant",
            "content": "a" * 550,
            "tool_calls": [{"id": "tool-1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "tool-1", "content": "t" * 550},
        {"role": "user", "content": "u2" * 275},
        {"role": "assistant", "content": "a2" * 275},
        {"role": "user", "content": "u3" * 275},
        {"role": "assistant", "content": "a3" * 275},
    ]

    summary = await manager._summarize_messages(messages, model="openai/gpt-5.4")

    assert summary == "summary-3"
    # Two chunk summaries plus one deterministic reduction request.
    assert len(manager.llm_service.prompts) == 3
    assert "lookup" in manager.llm_service.prompts[0]
    assert "lookup" not in manager.llm_service.prompts[1]


@pytest.mark.asyncio
async def test_multi_chunk_reduce_stays_within_the_summarizer_budget(monkeypatch):
    """The reduce step is budgeted like the map step, not assumed to fit.

    The map step already caps each chunk prompt by binary search, but its
    outputs were then joined into a single reduce prompt with nothing bounding
    the join. Enough chunks and that prompt exceeds the summarizer's own
    window, turning a routine compaction into a failed turn.
    """
    manager = ConversationMemoryManager(
        config=MemoryConfig(summary_max_tokens=200),
        llm_service=_LongSummaryLLMService(summary_chars=1_200),
    )
    monkeypatch.setattr(conversation_memory_module, "get_model_context_window", lambda _model: 3_000)
    monkeypatch.setattr(
        conversation_memory_module,
        "_count_message_tokens",
        lambda messages, _model: sum(len(message.get("content", "")) for message in messages),
    )

    messages: list[dict[str, object]] = []
    for index in range(6):
        messages.append({"role": "user", "content": f"u{index}" * 300})
        messages.append({"role": "assistant", "content": f"a{index}" * 300})

    summary = await manager._summarize_messages(messages, model="openai/gpt-5.4")

    assert summary.startswith("s")
    budget = manager._summary_prompt_budget("openai/gpt-5.4", output_tokens=200)
    assert [prompt for prompt in manager.llm_service.prompts if len(prompt) > budget] == []
    # More than the map calls: the reduce folded in budget-sized batches.
    assert len(manager.llm_service.prompts) > 3


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["openai/gpt-5.4", "anthropic/claude-sonnet-4-5-20250929"])
async def test_real_tokenizer_charges_a_nonzero_base_for_an_empty_message_list(model):
    """``count_outbound_context_tokens`` subtracts a per-message base charge.

    It counts each message alone, then removes ``empty_tokens`` for every
    message past the first so the chat-template overhead is paid once. That
    correction is only a correction while the real tokenizer charges something
    for an empty list — at zero the per-message base is counted N times and the
    outbound guard over-reports every request. Deliberately runs the real
    counter: a stubbed one cannot answer this.
    """
    assert await conversation_memory_module.count_message_tokens([], model) > 0


def test_checkpoint_fingerprint_is_required_for_reuse():
    checkpoint = MemoryCheckpoint(
        summary_text="summary",
        covered_until_seq=2,
        keep_messages=2,
        summary_model="openai/gpt-5.4-mini",
    )

    assert is_memory_checkpoint_compatible(checkpoint, keep_messages=2, summary_model=None) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["automatic", "real-pressure", "manual", "recovery"])
async def test_history_sizing_uses_tool_previews_but_retains_original_messages(mode, monkeypatch):
    """Preview-sized history avoids needless summaries and retains complete recent tool turns."""
    from framework.tools import result_bounding

    model = "anthropic/claude-sonnet-4-5"
    original_window = conversation_memory_module.get_model_context_window

    def context_window(selected_model):
        return 8_000 if selected_model == model else original_window(selected_model)

    monkeypatch.setattr(conversation_memory_module, "get_model_context_window", context_window)
    monkeypatch.setattr(result_bounding, "get_model_context_window", context_window)
    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=3, summary_max_tokens=300, compaction_threshold_pct=60, recent_tail_pct=0.5),
        llm_service=llm,
    )
    older_message = "Remember the approved budget is $4,000."
    if mode == "real-pressure":
        older_message += " budget" * 8_000
    history = _history(
        ("user", older_message),
        ("assistant", "I will keep that budget in mind."),
        ("user", "Look up the supporting evidence."),
        ("assistant", ""),
        ("tool", json.dumps({"evidence": "recent-evidence-marker " + "你好🙂" * 5_000}, ensure_ascii=False)),
        ("user", "What should we do next?"),
    )
    history[-3]["tool_calls"] = [
        {"id": "call_evidence", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
    ]
    history[-2].update(tool_call_id="call_evidence", name="lookup")
    original_history = deepcopy(history)
    _, compaction_limit = manager.config.compaction_limit_for(model)
    assert await manager.count_history_tokens(history, model=model) > compaction_limit
    projected = await manager.fit_tool_messages_to_model(history, model=model)
    projected_tokens = await manager.count_history_tokens(projected, model=model)
    assert (projected_tokens > compaction_limit) is (mode == "real-pressure")

    if mode == "recovery":
        result = await manager.reactive_recovery(history, model=model)
    else:
        result = await manager.manage_conversation_history(
            history,
            active_model=model,
            summarize_even_if_under_limit=mode == "manual",
        )

    assert history == original_history
    if mode == "automatic":
        assert result is history
        assert llm.prompts == []
    else:
        assert len(llm.prompts) == 1
        assert "Remember the approved budget is $4,000." in llm.prompts[0]
        assert "recent-evidence-marker" not in llm.prompts[0]
        assert result[1]["content"] == conversation_summary_event("summary-1")
        assert len(result) == 5
        assert all(actual is original for actual, original in zip(result[-3:], history[-3:], strict=True))
    assert await manager.fit_tool_messages_to_model(result, model=model) == (
        projected if mode == "automatic" else [result[0], result[1], *projected[-3:]]
    )


@pytest.mark.asyncio
async def test_irreducible_summary_turn_raises_terminal_sizing_error(monkeypatch):
    monkeypatch.setattr(conversation_memory_module, "get_model_context_window", lambda _model: 200)
    monkeypatch.setattr(
        conversation_memory_module,
        "_count_message_tokens",
        lambda messages, _model: sum(len(message.get("content", "")) for message in messages),
    )
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=1, summary_max_tokens=100),
        llm_service=_FakeLLMService(),
    )

    with pytest.raises(HistoryBudgetExceeded):
        await manager.manage_conversation_history(
            [
                {"role": "user", "content": "x" * 500},
                {"role": "assistant", "content": "answer"},
            ],
            active_model="openai/gpt-5.4",
        )


@pytest.mark.asyncio
async def test_force_refresh_passes_prior_summary_when_old_msgs_starts_with_summary(monkeypatch):
    """When ``old_msgs[0]`` is a ``<conversation_summary>`` event message, the
    summarizer is called with ``prior_summary`` set and the summary message
    excluded from the LLM input — re-summarizing the summary blob would waste
    tokens and drift quality."""

    async def _get_checkpoint(conversation_id: str):  # noqa: ARG001
        return None

    async def _compare_and_set(conversation_id, checkpoint, expected_updated_at):  # noqa: ARG001
        return True

    async def _add_event(**kwargs):  # noqa: ARG001
        return None

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))
    monkeypatch.setattr(ConversationService, "add_system_event_part", staticmethod(_add_event))

    captured: dict[str, object] = {}

    async def _fake_summarize(self, messages, *, model, prior_summary=None, usage_context=None, material_sink=None):  # noqa: ARG001
        captured["messages"] = list(messages)
        captured["prior_summary"] = prior_summary
        return "fresh summary"

    monkeypatch.setattr(ConversationMemoryManager, "_summarize_messages", _fake_summarize)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=2),
        llm_service=llm,
    )

    summary_msg = {"role": "user", "content": conversation_summary_event("prior summary text")}
    history = [{"role": "system", "content": "system"}, summary_msg]
    for i in range(6):
        history.append({"role": "user", "content": f"u{i}"})
        history.append({"role": "assistant", "content": f"a{i}"})
    _history_with_seqs(history, [None, *range(1, len(history))])

    await manager.manage_conversation_history(
        history,
        conversation_id="conv_n9",
        force_refresh_summary=True,
    )

    # The summarizer received prior_summary set to the inner text (markers stripped)
    # and old_msgs WITHOUT the leading summary message.
    assert captured["prior_summary"] == "prior summary text"
    assert all(
        "<conversation_summary>" not in (m.get("content") or "")
        for m in captured["messages"]
        if isinstance(m.get("content"), str)
    )


@pytest.mark.asyncio
async def test_incremental_delta_strips_leading_summary_from_messages(monkeypatch):
    """When the incremental-delta path runs and ``delta_msgs[0]`` is a
    ``<conversation_summary>`` event message (its seq sits past the
    checkpoint's ``covered_until_seq``), it must be stripped before being
    handed to the summarizer. Otherwise the LLM is asked to re-summarize the
    existing summary alongside the delta."""

    checkpoint_store: dict[str, dict] = {
        "conv_incremental_summary": {
            "summary_text": "checkpoint summary",
            "covered_until_seq": 0,
            "keep_messages": 2,
            "summary_model": "openai/gpt-5.4-mini",
            "fingerprint": build_memory_checkpoint_fingerprint(
                keep_messages=2, summary_model="openai/gpt-5.4"
            ).model_dump(),
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
    }

    async def _get_checkpoint(conversation_id: str):
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(conversation_id, checkpoint, expected_updated_at):
        current = checkpoint_store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        checkpoint_store[conversation_id] = checkpoint
        return True

    async def _add_event(**kwargs):  # noqa: ARG001
        return None

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))
    monkeypatch.setattr(ConversationService, "add_system_event_part", staticmethod(_add_event))

    captured: dict[str, object] = {}

    async def _fake_summarize(self, messages, *, model, prior_summary=None, usage_context=None, material_sink=None):  # noqa: ARG001
        captured["messages"] = list(messages)
        captured["prior_summary"] = prior_summary
        return "incremental summary"

    monkeypatch.setattr(ConversationMemoryManager, "_summarize_messages", _fake_summarize)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=2),
        llm_service=llm,
    )

    summary_msg = {"role": "user", "content": conversation_summary_event("prior summary text")}
    history = [{"role": "system", "content": "system"}, summary_msg]
    for i in range(6):
        history.append({"role": "user", "content": f"u{i}"})
        history.append({"role": "assistant", "content": f"a{i}"})
    _history_with_seqs(history, [None, *range(1, len(history))])

    await manager.manage_conversation_history(
        history,
        conversation_id="conv_incremental_summary",
        summarize_even_if_under_limit=True,
        allow_background_checkpoint_refresh=False,
    )

    # The summarizer hit the incremental-delta path: prior_summary comes from
    # the existing checkpoint, and the summary message is excluded from the
    # messages-to-summarize arg.
    assert captured["prior_summary"] == "checkpoint summary"
    assert all(
        "<conversation_summary>" not in (m.get("content") or "")
        for m in captured["messages"]
        if isinstance(m.get("content"), str)
    )


# Public-text tool-call protocol leak shape (see tests/unit/framework/test_prompts_utils.py).
_PROTOCOL_LEAK = 'to=get_email leaked-protocol-fragment json {"email_id":"bf93c464-9241-4f0e-4ba'
_ARTIFACT_PLACEHOLDER = "[corrupted tool-call artifact removed]"


def test_format_messages_sanitizes_assistant_text_for_summarizer():
    manager = ConversationMemoryManager(config=MemoryConfig())
    formatted = manager._format_messages(
        [
            {"role": "user", "content": f"User pasted {_PROTOCOL_LEAK} for context."},
            {"role": "assistant", "content": f"Fetching now. {_PROTOCOL_LEAK}"},
            {"role": "tool", "content": "tool output stays verbatim"},
        ]
    )

    # Assistant text is scrubbed before it reaches the summarizer prompt;
    # user-authored and tool content are rendered verbatim.
    assert formatted[0] == f"User: User pasted {_PROTOCOL_LEAK} for context."
    assert formatted[1] == f"Assistant: Fetching now. {_ARTIFACT_PLACEHOLDER}"
    assert formatted[2] == "Tool result: tool output stays verbatim"


def test_extract_prior_summary_sanitizes_stored_summary_event():
    summary_msg = {"role": "user", "content": conversation_summary_event(f"Earlier summary {_PROTOCOL_LEAK}")}
    prior_summary, remaining = ConversationMemoryManager._extract_prior_summary(
        [summary_msg, {"role": "user", "content": "new message"}]
    )

    assert prior_summary == f"Earlier summary {_ARTIFACT_PLACEHOLDER}"
    assert remaining == [{"role": "user", "content": "new message"}]


def test_extract_prior_summary_ignores_user_content_mentioning_tag():
    """A user turn whose content merely contains the ``<conversation_summary>``
    substring must NOT be mistaken for a system-generated prior summary — the
    real summary is a ``<system_events>`` envelope, not arbitrary user text.

    Without strict detection the user turn is mis-extracted as the summary and
    dropped from the summarizer input."""
    user_msg = {
        "role": "user",
        "content": "Why did my <conversation_summary>foo</conversation_summary> tag get mangled?",
    }
    assistant_msg = {"role": "assistant", "content": "Let me check."}
    prior_summary, remaining = ConversationMemoryManager._extract_prior_summary([user_msg, assistant_msg])

    assert prior_summary is None
    assert remaining == [user_msg, assistant_msg]


def test_is_conversation_summary_message_requires_system_events_envelope():
    """Only the genuine ``<system_events>`` summary envelope counts — a bare
    ``<conversation_summary>`` substring in user/tool content does not."""
    genuine = {"role": "user", "content": conversation_summary_event("real summary")}
    assert ConversationMemoryManager._is_conversation_summary_message(genuine) is True

    spoofed = {"role": "user", "content": "see <conversation_summary>x</conversation_summary> above"}
    assert ConversationMemoryManager._is_conversation_summary_message(spoofed) is False


def test_extract_summary_text_sanitizes_protocol_leak_from_summarizer_output():
    response = types.SimpleNamespace(
        choices=[
            types.SimpleNamespace(
                message=types.SimpleNamespace(content=f"The user asked about email. {_PROTOCOL_LEAK}")
            )
        ]
    )
    out = ConversationMemoryManager._extract_summary_text(response)
    assert out == f"The user asked about email. {_ARTIFACT_PLACEHOLDER}"


@pytest.mark.asyncio
async def test_load_checkpoint_scrubs_stored_summary(monkeypatch):
    conv_id = "conv_scrub_on_load"
    stored = MemoryCheckpoint(
        summary_text=f"Earlier the assistant emitted {_PROTOCOL_LEAK}",
        covered_until_seq=7,
        keep_messages=2,
    ).model_dump()
    original_updated_at = stored["updated_at"]
    checkpoint_store = {conv_id: stored}
    persisted: dict[str, object] = {}
    warnings: list[tuple[str, dict]] = []

    async def _get_checkpoint(conversation_id: str):
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        persisted["conversation_id"] = conversation_id
        persisted["checkpoint"] = checkpoint
        persisted["expected_updated_at"] = expected_updated_at
        current = checkpoint_store.get(conversation_id)
        if current and current["updated_at"] == expected_updated_at:
            checkpoint_store[conversation_id] = checkpoint
            return True
        return False

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))
    monkeypatch.setattr(
        conversation_memory_module.logger,
        "warning",
        lambda message, **kwargs: warnings.append((message, kwargs)),
    )

    manager = ConversationMemoryManager(config=MemoryConfig(keep_messages=2))
    checkpoint = await manager._load_checkpoint(conv_id)

    assert checkpoint is not None
    assert checkpoint.summary_text == f"Earlier the assistant emitted {_ARTIFACT_PLACEHOLDER}"
    assert checkpoint_store[conv_id]["summary_text"] == f"Earlier the assistant emitted {_ARTIFACT_PLACEHOLDER}"
    assert persisted["conversation_id"] == conv_id
    assert persisted["expected_updated_at"] == original_updated_at
    checkpoint_warnings = [
        warning for warning in warnings if warning[1].get("event") == "memory.checkpoint.summary_sanitized"
    ]
    assert checkpoint_warnings == [
        (
            "Sanitized stored memory checkpoint summary",
            {
                "event": "memory.checkpoint.summary_sanitized",
                "data": {
                    "conversation_id": conv_id,
                    "checkpoint_scope": None,
                    "covered_until_seq": 7,
                    "repair_persisted": True,
                    "original_chars": len(stored["summary_text"]),
                    "sanitized_chars": len(checkpoint.summary_text),
                },
            },
        )
    ]
    assert _PROTOCOL_LEAK not in repr(warnings)


@pytest.mark.asyncio
async def test_load_checkpoint_returns_sanitized_summary_when_repair_cas_misses(monkeypatch):
    stored = MemoryCheckpoint(
        summary_text=f"Earlier the assistant emitted {_PROTOCOL_LEAK}",
        covered_until_seq=11,
        keep_messages=2,
    ).model_dump()

    async def _get_checkpoint(conversation_id: str):  # noqa: ARG001
        return stored

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):  # noqa: ARG001
        return False

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))

    manager = ConversationMemoryManager(config=MemoryConfig(keep_messages=2))
    checkpoint = await manager._load_checkpoint("conv_scrub_cas_miss")

    assert checkpoint is not None
    assert checkpoint.covered_until_seq == 11
    assert checkpoint.summary_text == f"Earlier the assistant emitted {_ARTIFACT_PLACEHOLDER}"
    assert stored["summary_text"] == f"Earlier the assistant emitted {_PROTOCOL_LEAK}"


@pytest.mark.asyncio
async def test_load_checkpoint_repairs_scoped_stored_summary(monkeypatch):
    conv_id = "conv_scoped_scrub_on_load"
    scope_key = "child-agent"
    stored = MemoryCheckpoint(
        summary_text=f"Scoped summary included {_PROTOCOL_LEAK}",
        covered_until_seq=13,
        keep_messages=2,
    ).model_dump()
    checkpoint_store = {(conv_id, scope_key): stored}
    persisted: dict[str, object] = {}

    async def _get_scoped_checkpoint(conversation_id: str, loaded_scope_key: str):
        return checkpoint_store.get((conversation_id, loaded_scope_key))

    async def _compare_and_set_scoped(
        conversation_id: str,
        scope_key: str,
        checkpoint: dict,
        expected_updated_at: str | None,
    ):
        persisted["conversation_id"] = conversation_id
        persisted["scope_key"] = scope_key
        persisted["checkpoint"] = checkpoint
        persisted["expected_updated_at"] = expected_updated_at
        current = checkpoint_store.get((conversation_id, scope_key))
        if current and current["updated_at"] == expected_updated_at:
            checkpoint_store[(conversation_id, scope_key)] = checkpoint
            return True
        return False

    async def _unexpected_get_checkpoint(conversation_id: str):  # noqa: ARG001
        raise AssertionError("unscoped checkpoint load should not run")

    async def _unexpected_compare_and_set(
        conversation_id: str,  # noqa: ARG001
        checkpoint: dict,  # noqa: ARG001
        expected_updated_at: str | None,  # noqa: ARG001
    ):
        raise AssertionError("unscoped checkpoint repair should not run")

    monkeypatch.setattr(ConversationService, "get_scoped_memory_checkpoint", staticmethod(_get_scoped_checkpoint))
    monkeypatch.setattr(
        ConversationService,
        "compare_and_set_scoped_memory_checkpoint",
        staticmethod(_compare_and_set_scoped),
    )
    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_unexpected_get_checkpoint))
    monkeypatch.setattr(
        ConversationService,
        "compare_and_set_memory_checkpoint",
        staticmethod(_unexpected_compare_and_set),
    )

    manager = ConversationMemoryManager(config=MemoryConfig(keep_messages=2))
    checkpoint = await manager._load_checkpoint(conv_id, checkpoint_scope_key=scope_key)

    assert checkpoint is not None
    assert checkpoint.covered_until_seq == 13
    assert checkpoint.summary_text == f"Scoped summary included {_ARTIFACT_PLACEHOLDER}"
    assert checkpoint_store[(conv_id, scope_key)]["summary_text"] == f"Scoped summary included {_ARTIFACT_PLACEHOLDER}"
    assert persisted["conversation_id"] == conv_id
    assert persisted["scope_key"] == scope_key


def _summary_headed_history(prior_summary_text: str, *pairs: tuple[str, str]) -> list[dict]:
    """History whose head is a prior-compaction ``conversation_summary`` event,
    matching what the execution endpoint injects at ``history[0]``."""
    result: list[dict] = [{"role": "user", "content": conversation_summary_event(prior_summary_text)}]
    result.append({"role": "system", "content": "system prompt"})
    for role, content in pairs:
        result.append({"role": role, "content": content})
    return result


@pytest.mark.asyncio
async def test_summary_headed_history_does_not_duplicate_summary(monkeypatch):
    """A history that already starts with a prior summary must fold that
    summary into ``prior_summary`` rather than anchoring it and stacking a
    fresh summary in front of it (the multi-compaction stale-pin bug)."""
    checkpoint_store: dict[str, dict] = {}

    async def _get_checkpoint(conversation_id: str):
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        current = checkpoint_store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        checkpoint_store[conversation_id] = checkpoint
        return True

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))

    captured: dict[str, object] = {}

    async def _fake_summarize(self, messages, *, model, prior_summary=None, usage_context=None, material_sink=None):  # noqa: ARG001
        captured["messages"] = list(messages)
        captured["prior_summary"] = prior_summary
        return "rebuilt summary"

    monkeypatch.setattr(ConversationMemoryManager, "_summarize_messages", _fake_summarize)

    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=2),
        llm_service=_FakeLLMService(),
    )
    conv_id = "conv_summary_headed"
    # Summary head is None (synthetic), real rows follow. Each message carries
    # its source part seq stamped under ``_seq``.
    history = _history_with_seqs(
        _summary_headed_history(
            "prior summary text",
            ("user", "u1"),
            ("assistant", "a1"),
            ("user", "u2"),
            ("assistant", "a2"),
            ("user", "u3"),
        ),
        [None, None, 1, 2, 3, 4, 5],
    )

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id=conv_id,
        summarize_even_if_under_limit=True,
    )

    # Exactly one conversation_summary message in the pruned output.
    summary_msgs = [m for m in pruned if isinstance(m.get("content"), str) and "<conversation_summary>" in m["content"]]
    assert len(summary_msgs) == 1
    # The prior summary was folded in, not re-summarized as a message.
    assert captured["prior_summary"] == "prior summary text"
    assert all(
        "<conversation_summary>" not in (m.get("content") or "")
        for m in captured["messages"]
        if isinstance(m.get("content"), str)
    )


@pytest.mark.asyncio
async def test_synthetic_seq_collision_slices_summarizer_input_positionally(monkeypatch):
    """A None-seq message mid-history is assigned a synthetic ordering seq that
    can numerically collide with a later real part seq. Coverage must be
    counted positionally (last real seq within coverage) so the incremental
    delta slice is neither short nor duplicated."""
    # Existing checkpoint covers real seq 2.
    checkpoint_store: dict[str, dict] = {
        "conv_synth_collision": {
            "summary_text": "covers through seq 2",
            "covered_until_seq": 2,
            "keep_messages": 2,
            "summary_model": "openai/gpt-5.4-mini",
            "fingerprint": build_memory_checkpoint_fingerprint(
                keep_messages=2, summary_model="openai/gpt-5.4"
            ).model_dump(),
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
    }

    async def _get_checkpoint(conversation_id: str):
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        current = checkpoint_store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        checkpoint_store[conversation_id] = checkpoint
        return True

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))

    captured: dict[str, object] = {}

    async def _fake_summarize(self, messages, *, model, prior_summary=None, usage_context=None, material_sink=None):  # noqa: ARG001
        captured["delta"] = [m.get("content") for m in messages]
        captured["prior_summary"] = prior_summary
        return "updated summary"

    monkeypatch.setattr(ConversationMemoryManager, "_summarize_messages", _fake_summarize)

    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=2),
        llm_service=_FakeLLMService(),
    )
    # body messages: m1(seq1) m2(seq2) m3(None→synthetic 3) m4(seq3) m5(seq4) m6(seq5)
    # The synthetic seq for m3 is 3, which collides with m4's real seq 3.
    history = _history_with_seqs(
        [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "m1"},
            {"role": "assistant", "content": "m2"},
            {"role": "user", "content": "m3-noseq"},
            {"role": "assistant", "content": "m4"},
            {"role": "user", "content": "m5"},
            {"role": "assistant", "content": "m6"},
        ],
        [None, 1, 2, None, 3, 4, 5],
    )

    await manager.manage_conversation_history(
        history,
        conversation_id="conv_synth_collision",
        summarize_even_if_under_limit=True,
        # Block background path so the incremental synchronous delta is taken.
        allow_background_checkpoint_refresh=False,
    )

    # Checkpoint covers through real seq 2 (positionally body index 1 = m2).
    # keep_messages=2 → recent = last 2 (m5, m6); old = m1..m4. Delta after
    # the covered boundary = m3-noseq, m4. A value-wise count would wrongly
    # treat synthetic-3 == real-3 and drop/duplicate; positional slicing keeps
    # exactly the uncovered messages.
    assert captured["delta"] == ["m3-noseq", "m4"]
    assert captured["prior_summary"] == "covers through seq 2"


@pytest.mark.asyncio
async def test_checkpoint_loaded_with_synthetic_boundary_seq(monkeypatch):
    """When the target boundary message has a synthetic (None) seq, the existing
    checkpoint must still be READ (so no full re-summary), even though the
    durable WRITE is gated off."""
    load_calls = {"count": 0}
    checkpoint_store: dict[str, dict] = {
        "conv_synth_boundary": {
            "summary_text": "existing summary",
            "covered_until_seq": 2,
            "keep_messages": 2,
            "summary_model": "openai/gpt-5.4-mini",
            "fingerprint": build_memory_checkpoint_fingerprint(
                keep_messages=2, summary_model="openai/gpt-5.4"
            ).model_dump(),
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
    }

    async def _get_checkpoint(conversation_id: str):
        load_calls["count"] += 1
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(conversation_id, checkpoint, expected_updated_at):  # noqa: ARG001
        raise AssertionError("synthetic boundary must not persist a checkpoint")

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))

    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=2),
        llm_service=_FakeLLMService(),
    )
    # The boundary (last old message) has a synthetic seq.
    # m1=1, m2=2, m3=None(synthetic 3), m4=None(synthetic 4), m5=None(synthetic 5).
    # With keep_messages=2, old = m1..m3, boundary = m3 (synthetic).
    history = _history_with_seqs(
        [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "m1"},
            {"role": "assistant", "content": "m2"},
            {"role": "user", "content": "m3-noseq"},
            {"role": "assistant", "content": "m4"},
            {"role": "user", "content": "m5"},
        ],
        [None, 1, 2, None, None, None],
    )

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_synth_boundary",
        summarize_even_if_under_limit=True,
        allow_background_checkpoint_refresh=False,
    )

    # Checkpoint was loaded despite the synthetic boundary seq.
    assert load_calls["count"] >= 1
    # The existing summary was reused (no AssertionError from the write guard).
    summary_msgs = [m for m in pruned if isinstance(m.get("content"), str) and "<conversation_summary>" in m["content"]]
    assert len(summary_msgs) == 1


@pytest.mark.asyncio
async def test_no_duplicate_background_scheduling_while_pending(monkeypatch):
    """A second compaction pass while a background summary covering the same
    boundary is still pending must NOT fire another summarizer task."""
    import asyncio

    checkpoint_store: dict[str, dict] = {
        "conv_inflight": {
            "summary_text": "stale summary",
            "covered_until_seq": 1,
            "keep_messages": 2,
            "summary_model": "openai/gpt-5.4-mini",
            "fingerprint": build_memory_checkpoint_fingerprint(
                keep_messages=2, summary_model="openai/gpt-5.4"
            ).model_dump(),
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
    }

    async def _get_checkpoint(conversation_id: str, _scope_key: str):
        return checkpoint_store.get(conversation_id)

    monkeypatch.setattr(ConversationService, "get_scoped_memory_checkpoint", staticmethod(_get_checkpoint))

    # Gate the background summarizer so the task stays pending across both
    # passes; release it at the end so no task leaks.
    gate = asyncio.Event()
    summarize_calls = {"count": 0}

    async def _gated_summarize(self, messages, *, model, prior_summary=None, usage_context=None, material_sink=None):  # noqa: ARG001
        summarize_calls["count"] += 1
        await gate.wait()
        return "updated summary"

    monkeypatch.setattr(ConversationMemoryManager, "_summarize_messages", _gated_summarize)

    async def _compare_and_set(conversation_id, _scope_key, checkpoint, expected_updated_at):  # noqa: ARG001
        checkpoint_store[conversation_id] = checkpoint
        return True

    monkeypatch.setattr(
        ConversationService,
        "compare_and_set_scoped_memory_checkpoint",
        staticmethod(_compare_and_set),
    )

    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=2),
        llm_service=_FakeLLMService(),
    )
    history = _history(
        ("user", "u1"),
        ("assistant", "a1"),
        ("user", "u2"),
        ("assistant", "a2"),
        ("user", "u3"),
    )
    scheduled: list[bool] = []

    async def _wait_until(predicate, *, timeout=2.0):
        """Yield to the loop until *predicate* holds.

        Background settling spans several await hops (gate release → persist →
        record → finally). A fixed ``sleep`` is too short for that chain under
        CI load + coverage tracing, so poll the loop instead of guessing a
        duration.
        """
        deadline = asyncio.get_event_loop().time() + timeout
        while not predicate():
            assert asyncio.get_event_loop().time() < deadline, "condition not reached before timeout"
            await asyncio.sleep(0)

    # First pass schedules + fires the background refresh. The registry slot is
    # set synchronously when scheduling, so it is populated the moment the call
    # returns; wait for the task to actually reach the gated summarizer.
    await manager.manage_conversation_history(
        history,
        conversation_id="conv_inflight",
        checkpoint_scope_key="test-scope",
        summarize_even_if_under_limit=True,
        on_background_summarization_scheduled=lambda: scheduled.append(True),
    )
    await _wait_until(lambda: summarize_calls["count"] == 1)
    assert len(manager._inflight_summaries) == 1
    (pending_seq,) = manager._inflight_summaries.values()
    assert pending_seq == 3

    # Second pass with the same boundary must dedup — no new summarizer task.
    await manager.manage_conversation_history(
        history,
        conversation_id="conv_inflight",
        checkpoint_scope_key="test-scope",
        summarize_even_if_under_limit=True,
        on_background_summarization_scheduled=lambda: scheduled.append(True),
    )
    await asyncio.sleep(0)
    assert summarize_calls["count"] == 1
    assert scheduled == [True], "an in-flight deduplication must not claim a new schedule"

    # Release the gated task and drain it deterministically so its ``finally``
    # (which clears the registry slot) has definitely run before asserting.
    gate.set()
    await drain_background_tasks()
    assert manager._inflight_summaries == {}


@pytest.mark.asyncio
async def test_stale_checkpoint_gap_notice_emitted_with_synthetic_boundary_seq(monkeypatch):
    """A stale checkpoint whose uncovered body messages sit behind a recent tail
    with a SYNTHETIC ordering seq still drops those messages from context. The
    gap notice must be emitted (signal is ``checkpoint_is_stale``) so the model
    knows there is a hole — the synthetic-seq comparison may only refine wording,
    never suppress the notice."""
    checkpoint_store: dict[str, dict] = {
        "conv_gap_synthetic": {
            "summary_text": "stale-summary",
            # Covers only the first 2 body messages; target coverage is 4, so
            # messages 3 and 4 are dropped from context until the refresh lands.
            "covered_until_seq": 2,
            "keep_messages": 2,
            "summary_model": "openai/gpt-5.4-mini",
            "fingerprint": build_memory_checkpoint_fingerprint(
                keep_messages=2, summary_model="openai/gpt-5.4"
            ).model_dump(),
            "updated_at": "2026-01-01T00:00:00+00:00",
        }
    }

    async def _get_checkpoint(conversation_id: str):
        return checkpoint_store.get(conversation_id)

    async def _compare_and_set(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        checkpoint_store[conversation_id] = checkpoint
        return True

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get_checkpoint))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_compare_and_set))

    # Neutralize the background refresh so the test asserts only the returned
    # message shape without leaking a task.
    async def _no_background_refresh(self, **kwargs):  # noqa: ANN001, ANN003, ARG001
        return None

    monkeypatch.setattr(
        ConversationMemoryManager,
        "_schedule_background_summarization",
        _no_background_refresh,
    )

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=2),
        llm_service=llm,
    )

    # 6 body messages: first 4 real seqs (1..4), the recent tail (the last two)
    # carries synthetic ordering keys (no ``_seq``). With keep_messages=2 the
    # recent boundary is the first synthetic-seq message, so the OLD code set
    # ``earliest_recent_seq=None`` and suppressed the notice.
    history = _history_with_seqs(
        [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "u1"},
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a2"},
            {"role": "user", "content": "u3-synthetic"},
            {"role": "assistant", "content": "a3-synthetic"},
        ],
        [None, 1, 2, 3, 4, None, None],
    )

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_gap_synthetic",
        summarize_even_if_under_limit=True,
    )

    # No synchronous summarize — stale checkpoint reused immediately.
    assert len(llm.prompts) == 0
    contents = [m["content"] for m in pruned]
    gap_notices = [c for c in contents if "not fully reflected in the summary above yet" in c]
    assert len(gap_notices) == 1, "stale-branch gap notice must be emitted even with a synthetic boundary seq"
    _assert_history_gap_notice(gap_notices[0])
    # The stale summary is still surfaced ahead of the recent tail.
    _assert_conversation_summary_event(pruned[1])
