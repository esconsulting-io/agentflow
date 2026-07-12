"""Unit tests for ``app/endpoints/shared.py`` error assistant-message persistence."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.endpoints import shared

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_persist_error_assistant_message_emits_each_diagnostic_once(monkeypatch):
    record_segment = AsyncMock(return_value=None)
    monkeypatch.setattr(shared.ConversationService, "reserve_conversation_part_seq_block", AsyncMock(return_value=42))
    monkeypatch.setattr(shared.ExecutionService, "record_agent_text_segment", record_segment)

    await shared._persist_error_assistant_message(
        "conv_1",
        error_type="HTTPException",
        error_message="Internal error",
        error_info={
            "error_type": "HTTPException",
            "error_message": "Internal error",
            "error_source": "agentflow",
            "error_category": "internal_error",
            "retryable": True,
            "request_id": "root_1",
        },
        root_call_id="root_1",
    )

    kwargs = record_segment.await_args.kwargs
    assert kwargs["conversation_id"] == "conv_1"
    assert kwargs["seq"] == 42
    extra_metadata = kwargs["extra_metadata"]
    assert extra_metadata == {
        "is_error": True,
        "error_type": "HTTPException",
        "error_message": "Internal error",
        "error_source": "agentflow",
        "error_category": "internal_error",
        "retryable": True,
        "request_id": "root_1",
    }
    # Root endpoint failures carry no structured extras, so no nested
    # ``error_info`` duplicates the top-level diagnostics.
    assert "error_info" not in extra_metadata


@pytest.mark.asyncio
async def test_persist_error_assistant_message_classifies_when_no_error_info_given(monkeypatch):
    record_segment = AsyncMock(return_value=None)
    monkeypatch.setattr(shared.ConversationService, "reserve_conversation_part_seq_block", AsyncMock(return_value=7))
    monkeypatch.setattr(shared.ExecutionService, "record_agent_text_segment", record_segment)

    await shared._persist_error_assistant_message(
        "conv_2",
        error_type="RuntimeError",
        error_message="boom",
        root_call_id="root_2",
    )

    extra_metadata = record_segment.await_args.kwargs["extra_metadata"]
    assert extra_metadata["is_error"] is True
    assert extra_metadata["error_type"] == "RuntimeError"
    assert extra_metadata["error_message"] == "boom"
    assert extra_metadata["error_category"] == "internal_error"
    assert extra_metadata["error_source"] == "agentflow"
    assert extra_metadata["retryable"] is True
    assert "error_info" not in extra_metadata
