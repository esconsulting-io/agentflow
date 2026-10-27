"""Unit tests for ``tools/conversations/_render.py``."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from framework.agents.message_seq import SEQ_KEY
from framework.database.base import (
    AGENT_TEXT_PART_TYPE,
    ConversationData,
    ConversationRecallMatch,
)
from framework.prompts.utils import ARTIFACT_PLACEHOLDER
from framework.services.execution_contract import EXECUTION_REQUEST_PART_TYPES, EXECUTION_RESPONSE_PART_TYPES
from tools.conversations._render import (
    MAX_TOOL_ARGS_CHARS,
    RECALL_RECORDS_PREFACE,
    count_rendered_conversations,
    render_conversation_recall,
    render_current_conversation_recall,
    render_message_lines,
    render_part_line,
)

# Public-text tool-call protocol leak shape (see tests/unit/framework/test_prompts_utils.py).
PROTOCOL_LEAK = 'to=get_email leaked-protocol-fragment json {"email_id":"bf93c464-9241-4f0e-4ba'


def test_render_message_lines_renders_short_tool_args_as_full_json():
    message = {
        "role": "assistant",
        "content": "calling tool",
        "tool_calls": [
            {
                "function": {
                    "name": "lookup_user",
                    "arguments": '{"user_id": "u_42"}',
                }
            }
        ],
    }
    rendered = render_message_lines({**message, SEQ_KEY: 10})
    assert any(line.startswith("[seq:10 | Assistant] calling tool") for line in rendered)
    args_line = next(line for line in rendered if "Tool:lookup_user" in line)
    assert args_line == '[seq:10 | Tool:lookup_user] args={"user_id": "u_42"}'


def test_render_message_lines_truncates_long_tool_args_with_excerpt_marker():
    long_arg_value = "x" * 5000
    arguments_json = f'{{"foo": "{long_arg_value}"}}'
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "function": {
                    "name": "noisy_tool",
                    "arguments": arguments_json,
                }
            }
        ],
    }
    rendered = render_message_lines({**message, SEQ_KEY: 42})
    assert len(rendered) == 1
    args_line = rendered[0]

    # Truncated calls use ``args~=`` to flag the line is an excerpt, never
    # ``args=`` which would suggest the value is parseable JSON.
    assert " args~=" in args_line
    assert " args=" not in args_line
    # Truncation marker includes the original length so the LLM (or a human
    # debugging) can see how much was dropped.
    assert f"(truncated, full len {len(arguments_json)})" in args_line
    # The excerpt itself must be ``repr``-quoted, never a bare opening brace
    # that looks like the start of valid JSON.
    assert "args~='" in args_line or 'args~="' in args_line
    assert "args~={" not in args_line
    # Line stays within a reasonable upper bound — excerpt is capped near
    # ``MAX_TOOL_ARGS_CHARS`` plus the marker tail.
    assert len(args_line) <= MAX_TOOL_ARGS_CHARS + 100


def test_render_message_lines_handles_empty_arguments():
    message = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "function": {
                    "name": "no_args",
                    "arguments": "",
                }
            }
        ],
    }
    rendered = render_message_lines({**message, SEQ_KEY: 3})
    assert rendered == ["[seq:3 | Tool:no_args] args={}"]


def test_render_part_line_uses_same_truncation_marker_for_request_parts():
    sample_request_type = next(iter(EXECUTION_REQUEST_PART_TYPES))
    huge_payload = {"payload": "y" * 5000}
    part = SimpleNamespace(
        seq=7,
        part_type=sample_request_type,
        tool_name="oversized_tool",
        input_data=huge_payload,
        content=None,
    )
    rendered = render_part_line(part)
    assert len(rendered) == 1
    line = rendered[0]
    assert line.startswith("[seq:7 | Tool:oversized_tool]")
    assert " args~=" in line
    assert "(truncated, full len " in line


def test_render_part_line_uses_persisted_output_data_for_tool_responses():
    sample_response_type = next(iter(EXECUTION_RESPONSE_PART_TYPES))
    part = SimpleNamespace(
        seq=8,
        part_type=sample_response_type,
        tool_name="lookup",
        output_data={"renewal_date": "2026-09-30"},
        content=None,
    )

    rendered = render_part_line(part)

    assert rendered == ["[seq:8 | ToolResult:lookup] {'renewal_date': '2026-09-30'}"]


def test_render_part_line_renders_assistant_text():
    part = SimpleNamespace(
        seq=9,
        part_type=AGENT_TEXT_PART_TYPE,
        content="hello world",
    )
    rendered = render_part_line(part)
    assert rendered == ["[seq:9 | Assistant] hello world"]


def test_render_message_lines_skips_system_role():
    rendered = render_message_lines({"role": "system", "content": "secret", SEQ_KEY: 0})
    assert rendered == []


def test_render_message_lines_sanitizes_assistant_artifacts():
    message = {"role": "assistant", "content": f"Sure, fetching it now. {PROTOCOL_LEAK}"}
    rendered = render_message_lines({**message, SEQ_KEY: 5})
    assert rendered == [f"[seq:5 | Assistant] Sure, fetching it now. {ARTIFACT_PLACEHOLDER}"]


def test_render_message_lines_leaves_user_artifacts_verbatim():
    message = {"role": "user", "content": f"Why did you output {PROTOCOL_LEAK}?"}
    rendered = render_message_lines({**message, SEQ_KEY: 6})
    assert len(rendered) == 1
    assert PROTOCOL_LEAK in rendered[0]
    assert ARTIFACT_PLACEHOLDER not in rendered[0]


def test_render_part_line_sanitizes_assistant_part():
    part = SimpleNamespace(
        seq=11,
        part_type=AGENT_TEXT_PART_TYPE,
        content=f"Working on it. {PROTOCOL_LEAK}",
    )
    rendered = render_part_line(part)
    assert rendered == [f"[seq:11 | Assistant] Working on it. {ARTIFACT_PLACEHOLDER}"]


@pytest.mark.parametrize("max_total_chars", [500, 5_000])
async def test_render_conversation_recall_frames_records_and_preserves_evidence_within_budget(
    monkeypatch, max_total_chars
):
    """Even the smallest memory budget must retain framing and the recalled fact."""
    from framework.agents.agent import Agent

    async def fake_rebuild(*, conversation_id, parent_call_id):  # noqa: ARG001
        return [
            {"role": "user", "content": "renewal is due Friday. Acknowledge only.", SEQ_KEY: 1},
            {
                "role": "assistant",
                "content": "Found it — renewal is due Friday." + " Other context." * 100,
                SEQ_KEY: 2,
            },
        ]

    monkeypatch.setattr(Agent, "_rebuild_llm_history_from_parts", staticmethod(fake_rebuild))
    now = datetime.now(timezone.utc)
    match = ConversationRecallMatch(
        conversation=ConversationData(id="conv-1", title="Renewal", created_at=now, updated_at=now),
        anchor_seq=1,
        score=1.0,
    )

    body = await render_conversation_recall([match], max_total_chars=max_total_chars, max_matches=3)

    assert len(body) <= max_total_chars
    assert body.startswith(RECALL_RECORDS_PREFACE)
    assert '[Conversation] id="conv-1" title="Renewal"' in body
    assert "[seq:1 | User] renewal is due Friday. Acknowledge only." in body
    assert "[seq:2 | Assistant] Found it — renewal is due Friday." in body
    # The preface does not perturb section counting used for telemetry.
    assert count_rendered_conversations(body) == 1


async def test_recall_keeps_source_id_when_a_long_title_exhausts_the_budget(monkeypatch):
    """A truncated excerpt must still identify the conversation for drill-in."""
    from framework.agents.agent import Agent

    async def fake_rebuild(**_kwargs):
        return [{"role": "user", "content": "renewal is due Friday", SEQ_KEY: 1}]

    monkeypatch.setattr(Agent, "_rebuild_llm_history_from_parts", staticmethod(fake_rebuild))
    now = datetime.now(timezone.utc)
    match = ConversationRecallMatch(
        conversation=ConversationData(id="conv-source", title="Long title " * 100, created_at=now, updated_at=now),
        anchor_seq=1,
        score=1.0,
    )
    body = await render_conversation_recall([match], max_total_chars=500, max_matches=1)

    assert len(body) <= 500
    assert '[Conversation] id="conv-source"' in body


async def test_recall_omits_a_final_excerpt_when_its_source_id_would_be_truncated(monkeypatch):
    """Every surfaced excerpt must have a complete, usable source ID."""
    from framework.agents.agent import Agent

    async def fake_rebuild(**_kwargs):
        return [{"role": "user", "content": "renewal is due Friday" + " More context." * 20, SEQ_KEY: 1}]

    monkeypatch.setattr(Agent, "_rebuild_llm_history_from_parts", staticmethod(fake_rebuild))
    now = datetime.now(timezone.utc)
    matches = [
        ConversationRecallMatch(
            conversation=ConversationData(id=conv_id, title="Renewal", created_at=now, updated_at=now),
            anchor_seq=1,
            score=1.0,
        )
        for conv_id in ("conv-first", "conv-second")
    ]
    first = await render_conversation_recall(matches[:1], max_total_chars=5_000, max_matches=1)
    body = await render_conversation_recall(matches, max_total_chars=len(first) + 40, max_matches=2)

    assert body == first


async def test_current_recall_renders_separated_match_windows_without_duplicate_parts(monkeypatch):
    from framework.services.conversation_service import ConversationService

    now = datetime.now(timezone.utc)
    conversation = ConversationData(id="conv-1", title="Current", created_at=now, updated_at=now)
    matches = [
        ConversationRecallMatch(conversation=conversation, anchor_seq=2, score=1.0),
        ConversationRecallMatch(conversation=conversation, anchor_seq=100, score=0.9),
    ]
    shared = SimpleNamespace(seq=3, part_type=AGENT_TEXT_PART_TYPE, content="shared nearby match")
    windows = {
        2: [
            SimpleNamespace(seq=1, part_type="user", content="first separated renewal"),
            shared,
        ],
        100: [
            shared,
            SimpleNamespace(seq=100, part_type="user", content="second separated renewal"),
        ],
    }

    async def get_window(_conversation_id, anchor_seq, *, radius, parent_call_id):  # noqa: ARG001
        return windows[anchor_seq]

    monkeypatch.setattr(ConversationService, "get_conversation_parts_around_seq", get_window)

    body = await render_current_conversation_recall(matches, max_total_chars=5_000)

    assert "first separated renewal" in body
    assert "second separated renewal" in body
    assert body.count("shared nearby match") == 1


async def test_current_recall_budget_keeps_highest_ranked_anchor_before_older_verbose_context(monkeypatch):
    from framework.services.conversation_service import ConversationService

    now = datetime.now(timezone.utc)
    conversation = ConversationData(id="conv-1", title="Current", created_at=now, updated_at=now)
    matches = [
        ConversationRecallMatch(conversation=conversation, anchor_seq=1000, score=1.0),
        ConversationRecallMatch(conversation=conversation, anchor_seq=10, score=0.2),
    ]
    windows = {
        1000: [SimpleNamespace(seq=1000, part_type="user", content="TOP-RANKED-MATCH")],
        10: [
            SimpleNamespace(seq=seq, part_type="user", content=f"older verbose context {seq} " + ("x" * 1000))
            for seq in range(30)
        ],
    }

    async def get_window(_conversation_id, anchor_seq, *, radius, parent_call_id):  # noqa: ARG001
        return windows[anchor_seq]

    monkeypatch.setattr(ConversationService, "get_conversation_parts_around_seq", get_window)

    body = await render_current_conversation_recall(matches, max_total_chars=2_000)

    assert "TOP-RANKED-MATCH" in body
    assert "older verbose context 10" in body


async def test_render_conversation_recall_empty_matches_returns_empty():
    assert await render_conversation_recall([], max_total_chars=5_000, max_matches=3) == ""
