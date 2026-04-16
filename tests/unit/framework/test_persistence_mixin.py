"""Unit tests for ``framework.agents._persistence_mixin.PersistenceMixin``.

The mixin owns two responsibilities:

1. Delegate ``_rebuild_llm_history_from_parts`` to the history rebuilder.
2. Wrap ``ExecutionService.record_text_segment`` in two ``*_safe`` helpers
   that ensure persistence failures never surface to the caller.

These tests pin both surfaces so future refactors can't accidentally
re-introduce a failure path that crashes the agent turn.
"""

from unittest.mock import AsyncMock, patch

import pytest

from framework.agents._persistence_mixin import PersistenceMixin
from framework.models.executable import ExecutionContext

pytestmark = pytest.mark.unit


class _Agent(PersistenceMixin):
    """Minimal concrete class so the mixin's bound-method helpers are callable."""


def _make_context(conversation_id: str | None = "conv_1", call_id: str = "call_1") -> ExecutionContext:
    return ExecutionContext(
        call_id=call_id,
        parent_call_id=None,
        root_call_id=call_id,
        conversation_id=conversation_id,
    )


# ---------------------------------------------------------------------------
# _rebuild_llm_history_from_parts — delegation contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rebuild_llm_history_delegates_to_history_rebuilder():
    """The mixin method must forward all its args to ``rebuild`` unchanged."""
    with patch(
        "framework.agents.history_rebuilder.rebuild",
        new=AsyncMock(return_value=[{"role": "user", "content": "hi"}]),
    ) as mock_rebuild:
        result = await PersistenceMixin._rebuild_llm_history_from_parts(
            "conv_abc",
            parent_call_id="parent_1",
            include_seq_map=True,
            min_seq=42,
        )

    mock_rebuild.assert_awaited_once_with("conv_abc", "parent_1", True, min_seq=42)
    assert result == [{"role": "user", "content": "hi"}]


@pytest.mark.asyncio
async def test_rebuild_llm_history_defaults_are_forwarded():
    with patch(
        "framework.agents.history_rebuilder.rebuild",
        new=AsyncMock(return_value=[]),
    ) as mock_rebuild:
        await PersistenceMixin._rebuild_llm_history_from_parts("conv_only")

    mock_rebuild.assert_awaited_once_with("conv_only", None, False, min_seq=None)


# ---------------------------------------------------------------------------
# _record_text_segment_safe
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_text_segment_safe_skips_when_no_conversation_id():
    agent = _Agent()
    ctx = _make_context(conversation_id=None)

    with patch(
        "framework.services.execution_service.ExecutionService.record_text_segment",
        new=AsyncMock(),
    ) as mock_record:
        await agent._record_text_segment_safe(
            context=ctx,
            parent_call_id=None,
            content="hello",
            seq=1,
            phase="final",
        )

    mock_record.assert_not_called()


@pytest.mark.asyncio
async def test_record_text_segment_safe_forwards_arguments():
    agent = _Agent()
    ctx = _make_context()
    extra = {"content_type": "markdown"}

    with patch(
        "framework.services.execution_service.ExecutionService.record_text_segment",
        new=AsyncMock(),
    ) as mock_record:
        await agent._record_text_segment_safe(
            context=ctx,
            parent_call_id="parent_1",
            content="body",
            seq=7,
            phase="pre-tool",
            extra_metadata=extra,
        )

    mock_record.assert_awaited_once_with(
        conversation_id="conv_1",
        call_id="call_1",
        parent_call_id="parent_1",
        root_call_id="call_1",
        content="body",
        seq=7,
        extra_metadata=extra,
    )


@pytest.mark.asyncio
async def test_record_text_segment_safe_swallows_persistence_errors():
    """If the DB write raises, the agent turn must not blow up — the caller
    treats text-segment persistence as best-effort.
    """
    agent = _Agent()
    ctx = _make_context()

    with patch(
        "framework.services.execution_service.ExecutionService.record_text_segment",
        new=AsyncMock(side_effect=ConnectionError("db down")),
    ):
        # Must not raise.
        await agent._record_text_segment_safe(
            context=ctx,
            parent_call_id=None,
            content="body",
            seq=7,
            phase="final",
        )


# ---------------------------------------------------------------------------
# _record_reasoning_segment_safe
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_reasoning_segment_safe_no_ops_on_empty_content():
    agent = _Agent()
    ctx = _make_context()

    with patch(
        "framework.services.execution_service.ExecutionService.record_text_segment",
        new=AsyncMock(),
    ) as mock_record:
        await agent._record_reasoning_segment_safe(
            context=ctx,
            parent_call_id=None,
            content="",
            seq=5,
            fallback_content_seq=10,
            phase="pre-tool-reasoning",
        )

    mock_record.assert_not_called()


@pytest.mark.asyncio
async def test_record_reasoning_segment_safe_uses_explicit_seq():
    agent = _Agent()
    ctx = _make_context()

    with patch(
        "framework.services.execution_service.ExecutionService.record_text_segment",
        new=AsyncMock(),
    ) as mock_record:
        await agent._record_reasoning_segment_safe(
            context=ctx,
            parent_call_id="parent_1",
            content="thinking...",
            seq=5,
            fallback_content_seq=10,
            phase="pre-tool-reasoning",
        )

    mock_record.assert_awaited_once()
    call_kwargs = mock_record.call_args.kwargs
    assert call_kwargs["seq"] == 5
    assert call_kwargs["content"] == "thinking..."
    # Reasoning metadata is always attached with the same contract.
    assert call_kwargs["extra_metadata"] == {
        "content_type": "reasoning",
        "show_in_timeline": True,  # bool(parent_call_id="parent_1")
    }


@pytest.mark.asyncio
async def test_record_reasoning_segment_safe_derives_seq_from_fallback():
    # When seq is None, reasoning must land *just before* the content seq so
    # it renders in the correct timeline position without overlapping.
    agent = _Agent()
    ctx = _make_context()

    with patch(
        "framework.services.execution_service.ExecutionService.record_text_segment",
        new=AsyncMock(),
    ) as mock_record:
        await agent._record_reasoning_segment_safe(
            context=ctx,
            parent_call_id=None,
            content="reasoning",
            seq=None,
            fallback_content_seq=10,
            phase="final_reasoning",
        )

    assert mock_record.call_args.kwargs["seq"] == 9


@pytest.mark.asyncio
async def test_record_reasoning_segment_safe_clamps_derived_seq_to_zero():
    # Edge: fallback_content_seq == 0 must not drop reasoning to -1.
    agent = _Agent()
    ctx = _make_context()

    with patch(
        "framework.services.execution_service.ExecutionService.record_text_segment",
        new=AsyncMock(),
    ) as mock_record:
        await agent._record_reasoning_segment_safe(
            context=ctx,
            parent_call_id=None,
            content="reasoning",
            seq=None,
            fallback_content_seq=0,
            phase="final_reasoning",
        )

    # ``fallback_content_seq=0`` is falsy, so the helper falls to the
    # absolute floor of 0 — never negative.
    assert mock_record.call_args.kwargs["seq"] == 0


@pytest.mark.asyncio
async def test_record_reasoning_segment_safe_falls_back_to_zero_when_fallback_missing():
    agent = _Agent()
    ctx = _make_context()

    with patch(
        "framework.services.execution_service.ExecutionService.record_text_segment",
        new=AsyncMock(),
    ) as mock_record:
        await agent._record_reasoning_segment_safe(
            context=ctx,
            parent_call_id=None,
            content="reasoning",
            seq=None,
            fallback_content_seq=None,
            phase="final_reasoning",
        )

    assert mock_record.call_args.kwargs["seq"] == 0


@pytest.mark.asyncio
async def test_record_reasoning_segment_safe_sets_show_in_timeline_for_nested_calls():
    """Root-level reasoning hides from the timeline; nested (parent_call_id
    set) reasoning surfaces. The mixin owns this rule so both call sites
    in agent.py stay in sync.
    """
    agent = _Agent()
    ctx = _make_context()

    with patch(
        "framework.services.execution_service.ExecutionService.record_text_segment",
        new=AsyncMock(),
    ) as mock_record:
        await agent._record_reasoning_segment_safe(
            context=ctx,
            parent_call_id=None,  # root-level
            content="reasoning",
            seq=1,
            fallback_content_seq=2,
            phase="final_reasoning",
        )
        await agent._record_reasoning_segment_safe(
            context=ctx,
            parent_call_id="parent_1",  # nested
            content="reasoning",
            seq=1,
            fallback_content_seq=2,
            phase="final_reasoning",
        )

    root_meta = mock_record.call_args_list[0].kwargs["extra_metadata"]
    nested_meta = mock_record.call_args_list[1].kwargs["extra_metadata"]
    assert root_meta["show_in_timeline"] is False
    assert nested_meta["show_in_timeline"] is True
