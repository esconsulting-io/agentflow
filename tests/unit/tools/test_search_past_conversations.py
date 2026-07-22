"""Unit tests for ``search_past_conversations``."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.message_seq import SEQ_KEY
from framework.context.tool_context import clear_context, set_agent_id, set_auth_principal
from framework.database.base import ConversationData, ConversationRecallMatch
from framework.exceptions import ToolError
from framework.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.conversations import search_past_conversations as spc

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _set_full_user_agent_context():
    set_full_context_fixture(
        bearer_token=None, tenant_id="t1", user_id=canonical_test_user_id("u1"), agent_id="MainAgent"
    )
    with patch.object(
        spc.SettingsService,
        "get_settings",
        new=AsyncMock(return_value={"capabilities": {"memoryEnabled": True}}),
    ):
        yield
    clear_context()


def _make_conversation(conv_id: str, title: str = "Renewal chat") -> ConversationData:
    now = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    return ConversationData(
        id=conv_id,
        user_id=canonical_test_user_id("u1"),
        agent_id="MainAgent",
        title=title,
        created_at=now,
        updated_at=now,
    )


def _make_match(conv_id: str, *, anchor_seq: int = 11, score: float = 0.42, title: str = "Renewal chat"):
    return ConversationRecallMatch(
        conversation=_make_conversation(conv_id, title=title),
        anchor_seq=anchor_seq,
        score=score,
    )


def _runtime_kwargs(conversation_id: str = "conv-current") -> dict[str, ToolRuntimeContext]:
    return {
        "runtime": build_tool_runtime_context(
            call_id="search-call",
            conversation_id=conversation_id,
            user_id=canonical_test_user_id("u1"),
            agent_id="MainAgent",
        )
    }


_HISTORY = [
    {"role": "user", "content": "When does Acme renewal close?", SEQ_KEY: 10},
    {"role": "assistant", "content": "Acme renewal closes Q3 this year.", SEQ_KEY: 11},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": '{"q":"renewal"}'}}
        ],
        SEQ_KEY: 12,
    },
    {"role": "tool", "name": "lookup", "content": "Acme: renewal=2026-09-30", SEQ_KEY: 13},
    {"role": "assistant", "content": "Confirmed: 2026-09-30.", SEQ_KEY: 14},
]


async def test_blank_query_raises_tool_error():
    with pytest.raises(ToolError, match="query is required"):
        await spc.search_past_conversations("   ", **_runtime_kwargs())


async def test_search_past_conversations_schema_exposes_query_bound():
    schema = spc.search_past_conversations.get().input_schema_openai
    assert schema["properties"]["query"]["maxLength"] == spc._MAX_QUERY_CHARS


async def test_overlong_query_raises_tool_error():
    with pytest.raises(ToolError, match="cannot exceed"):
        await spc.search_past_conversations("x" * (spc._MAX_QUERY_CHARS + 1), **_runtime_kwargs())


async def test_missing_user_id_raises_tool_error():
    set_auth_principal(None)
    set_agent_id("MainAgent")
    with pytest.raises(ToolError, match="user_id"):
        await spc.search_past_conversations("anything", **_runtime_kwargs())


async def test_missing_agent_id_raises_tool_error():
    set_full_context_fixture(bearer_token=None, tenant_id="t1", user_id=canonical_test_user_id("u1"), agent_id=None)
    with pytest.raises(ToolError, match="agent_id"):
        await spc.search_past_conversations("anything", **_runtime_kwargs())


async def test_memory_master_switch_disables_conversation_search():
    search = AsyncMock(return_value=[])
    with (
        patch.object(
            spc.SettingsService,
            "get_settings",
            new=AsyncMock(return_value={"capabilities": {"memoryEnabled": False}}),
        ),
        patch.object(spc.ConversationService, "search_conversations_for_recall", new=search),
        pytest.raises(ToolError, match="Memory is turned off"),
    ):
        await spc.search_past_conversations("renewal", **_runtime_kwargs())

    search.assert_not_awaited()


async def test_no_candidates_returns_plain_string_sentinel():
    with patch.object(
        spc.ConversationService,
        "search_conversations_for_recall",
        new=AsyncMock(return_value=[]),
    ) as mock_search:
        result = await spc.search_past_conversations("renewal", **_runtime_kwargs())

    assert isinstance(result, str)
    assert result == spc._EMPTY_CONTEXT
    mock_search.assert_awaited_once()
    # Verify agent_id is threaded through.
    _, kwargs = mock_search.call_args
    assert kwargs["agent_id"] == "MainAgent"
    assert kwargs["user_id"] == canonical_test_user_id("u1")
    assert kwargs["exclude_conversation_id"] == "conv-current"


async def test_query_is_forwarded_without_whitespace_repair():
    with patch.object(
        spc.ConversationService,
        "search_conversations_for_recall",
        new=AsyncMock(return_value=[]),
    ) as mock_search:
        await spc.search_past_conversations("renewal   timing", **_runtime_kwargs())

    args, _ = mock_search.call_args
    assert args[0] == "renewal   timing"


async def test_returns_plain_string_not_dict_and_includes_seq_prefix():
    match = _make_match("conv_abc", anchor_seq=11)
    rebuild = AsyncMock(return_value=_HISTORY)

    with (
        patch.object(
            spc.ConversationService,
            "search_conversations_for_recall",
            new=AsyncMock(return_value=[match]),
        ),
        patch("framework.agents.agent.Agent._rebuild_llm_history_from_parts", new=rebuild),
    ):
        result = await spc.search_past_conversations("renewal", **_runtime_kwargs())

    assert isinstance(result, str)
    assert '[Conversation] title="Renewal chat" id="conv_abc"' in result
    # Each rendered message line carries the underlying part seq from ``_seq``.
    assert "[seq:10 | User] When does Acme renewal close?" in result
    assert "[seq:11 | Assistant] Acme renewal closes Q3 this year." in result
    assert "[seq:12 | Tool:lookup]" in result
    assert "[seq:13 | ToolResult:lookup] Acme: renewal=2026-09-30" in result


async def test_history_rebuild_failure_is_logged_and_skipped():
    match = _make_match("conv_bad")
    rebuild = AsyncMock(side_effect=RuntimeError("broken"))

    with (
        patch.object(
            spc.ConversationService,
            "search_conversations_for_recall",
            new=AsyncMock(return_value=[match]),
        ),
        patch("framework.agents.agent.Agent._rebuild_llm_history_from_parts", new=rebuild),
    ):
        result = await spc.search_past_conversations("renewal", **_runtime_kwargs())

    assert result == spc._EMPTY_CONTEXT


async def test_history_rebuild_db_error_is_swallowed():
    """Per-turn auto-recall paths run inside ``asyncio.gather`` with no
    surrounding try/except — a ``SQLAlchemyError`` (or any uncategorized
    DB-layer exception) escaping ``_rebuild_llm_history_from_parts`` would
    fail the user's chat turn. The renderer must absorb all exceptions and
    treat them as "skip this match"."""
    from sqlalchemy.exc import SQLAlchemyError

    match = _make_match("conv_db_err")
    rebuild = AsyncMock(side_effect=SQLAlchemyError("connection lost"))

    with (
        patch.object(
            spc.ConversationService,
            "search_conversations_for_recall",
            new=AsyncMock(return_value=[match]),
        ),
        patch("framework.agents.agent.Agent._rebuild_llm_history_from_parts", new=rebuild),
    ):
        result = await spc.search_past_conversations("renewal", **_runtime_kwargs())

    assert result == spc._EMPTY_CONTEXT


async def test_passes_agent_id_filter_to_service():
    set_full_context_fixture(
        bearer_token=None, tenant_id="t1", user_id=canonical_test_user_id("u1"), agent_id="SubAgentX"
    )
    with patch.object(
        spc.ConversationService,
        "search_conversations_for_recall",
        new=AsyncMock(return_value=[]),
    ) as mock_search:
        await spc.search_past_conversations("anything", **_runtime_kwargs())

    _, kwargs = mock_search.call_args
    assert kwargs["agent_id"] == "SubAgentX"


async def test_anchor_seq_from_match_drives_window():
    """The window centres on the FTS-ranked anchor seq from the recall layer,
    not on an in-Python search of the rebuilt history. With anchor_seq=14
    (the last seq) we expect the window to land at the end of the history."""
    history = [{"role": "user", "content": f"msg {i}", SEQ_KEY: i} for i in range(20)]
    match = _make_match("conv_window", anchor_seq=18)
    rebuild = AsyncMock(return_value=history)

    with (
        patch.object(
            spc.ConversationService,
            "search_conversations_for_recall",
            new=AsyncMock(return_value=[match]),
        ),
        patch("framework.agents.agent.Agent._rebuild_llm_history_from_parts", new=rebuild),
    ):
        result = await spc.search_past_conversations("anything", **_runtime_kwargs())

    # Window is ±5 around anchor_seq=18 → seqs 13..19
    assert "[seq:13 | User] msg 13" in result
    assert "[seq:19 | User] msg 19" in result
    # seq 12 and below should be excluded.
    assert "[seq:12 | User] msg 12" not in result


async def test_time_range_is_validated_and_forwarded_as_naive_utc():
    with patch.object(
        spc.ConversationService,
        "search_conversations_for_recall",
        new=AsyncMock(return_value=[]),
    ) as mock_search:
        await spc.search_past_conversations(
            "renewal",
            start_datetime="2026-07-01T09:00:00-04:00",
            end_datetime="2026-07-08T09:00:00-04:00",
            **_runtime_kwargs(),
        )

    _, kwargs = mock_search.call_args
    assert kwargs["started_after"] == datetime(2026, 7, 1, 13, 0, 0)
    assert kwargs["started_before"] == datetime(2026, 7, 8, 13, 0, 0)


async def test_time_range_rejects_end_before_start():
    with pytest.raises(ToolError, match="end_datetime must be after start_datetime"):
        await spc.search_past_conversations(
            "renewal",
            start_datetime="2026-07-08T09:00:00-04:00",
            end_datetime="2026-07-01T09:00:00-04:00",
            **_runtime_kwargs(),
        )


async def test_render_drops_failed_matches_and_consumes_overfetched_candidates():
    """``render_conversation_recall`` must skip matches whose history rebuild
    raises and continue rendering the remaining candidates. Combined with the
    FTS overfetch buffer in ``auto_recall_conversations``, this
    keeps the visible section count at ``max_matches`` even when a few
    matches fail mid-render. Without the buffer + skip, the user would see
    fewer than the requested ``conversation_limit`` blocks."""
    from sqlalchemy.exc import SQLAlchemyError

    from tools.conversations._render import render_conversation_recall

    matches = [_make_match(f"conv_{i}", anchor_seq=11) for i in range(5)]

    # First two rebuilds fail (e.g. transient DB hiccup), last three succeed.
    side_effects = [
        SQLAlchemyError("connection lost"),
        SQLAlchemyError("connection lost"),
        _HISTORY,
        _HISTORY,
        _HISTORY,
    ]
    rebuild = AsyncMock(side_effect=side_effects)

    with patch("framework.agents.agent.Agent._rebuild_llm_history_from_parts", new=rebuild):
        result = await render_conversation_recall(
            matches,
            max_total_chars=12_000,
            max_matches=3,
        )

    # Exactly three rendered sections — failures were skipped, not counted.
    assert result.count('[Conversation] title="Renewal chat"') == 3
    # The three successful matches are the last three (conv_2, conv_3, conv_4).
    assert 'id="conv_0"' not in result
    assert 'id="conv_1"' not in result
    assert 'id="conv_2"' in result
    assert 'id="conv_3"' in result
    assert 'id="conv_4"' in result


async def test_render_rebuilds_candidate_histories_concurrently():
    from tools.conversations._render import render_conversation_recall

    matches = [_make_match(f"conv_{i}", anchor_seq=11) for i in range(5)]
    started: list[str] = []
    all_started = asyncio.Event()
    release = asyncio.Event()

    async def rebuild(*, conversation_id: str, parent_call_id: str | None):  # noqa: ARG001
        started.append(conversation_id)
        if len(started) == len(matches):
            all_started.set()
        await release.wait()
        return _HISTORY

    async def release_after_all_started():
        await asyncio.wait_for(all_started.wait(), timeout=1)
        release.set()

    with patch("framework.agents.agent.Agent._rebuild_llm_history_from_parts", new=rebuild):
        rendered, _ = await asyncio.gather(
            render_conversation_recall(matches, max_total_chars=12_000, max_matches=5),
            release_after_all_started(),
        )

    assert started == [f"conv_{i}" for i in range(5)]
    positions = [rendered.index(f'id="conv_{i}"') for i in range(5)]
    assert positions == sorted(positions)


async def test_render_returns_empty_string_when_all_matches_fail():
    """When every match's history rebuild fails, the renderer returns ``""``.
    ``format_conversation_recall`` then collapses that to ``None`` so the
    chat / sub-agent / preview call sites short-circuit the
    ``named_context_block("past_conversations", ...)`` injection rather than
    emitting an empty block."""
    from sqlalchemy.exc import SQLAlchemyError

    from tools.conversations._render import format_conversation_recall, render_conversation_recall

    matches = [_make_match(f"conv_{i}", anchor_seq=11) for i in range(3)]
    rebuild = AsyncMock(side_effect=SQLAlchemyError("connection lost"))

    with patch("framework.agents.agent.Agent._rebuild_llm_history_from_parts", new=rebuild):
        rendered = await render_conversation_recall(matches, max_total_chars=12_000, max_matches=3)
        formatted = await format_conversation_recall(matches, max_total_chars=12_000, max_matches=3)

    assert rendered == ""
    assert formatted is None


async def test_count_rendered_conversations_reflects_rendered_sections_not_raw_matches():
    """``enrichment_data["conversation_recall"]["count"]`` must reflect what
    the LLM actually sees, not the size of the raw FTS candidate list.

    Setup: ``conversation_limit=1`` + 4 input matches (the recall layer's
    overfetch buffer pulls 3 extra so a render failure or two doesn't
    starve the user). The first two matches fail
    ``_rebuild_llm_history_from_parts``; the remaining two succeed, but
    ``max_matches=1`` caps the visible count at 1.

    Without the fix, the chat/sub-agent endpoints reported
    ``count=4`` (raw match list length). With the fix they report
    ``count=1`` (one ``[Conversation]`` section header in the body).
    """
    from sqlalchemy.exc import SQLAlchemyError

    from tools.conversations._render import count_rendered_conversations, render_conversation_recall

    matches = [_make_match(f"conv_{i}", anchor_seq=11) for i in range(4)]
    rebuild = AsyncMock(
        side_effect=[
            SQLAlchemyError("connection lost"),
            SQLAlchemyError("connection lost"),
            _HISTORY,
            _HISTORY,
        ]
    )

    with patch("framework.agents.agent.Agent._rebuild_llm_history_from_parts", new=rebuild):
        body = await render_conversation_recall(matches, max_total_chars=12_000, max_matches=1)

    assert count_rendered_conversations(body) == 1
    # Sanity check: the rendered body shows exactly one conversation section.
    assert body.count("[Conversation] ") == 1
    # And the raw match list (which the buggy code counted) is 4 — verifying
    # the regression scenario this test guards against is non-trivial.
    assert len(matches) == 4


async def test_count_rendered_conversations_handles_none_and_empty():
    """The helper is called from the endpoints inside a truthy gate on the
    rendered body, but defend the empty/``None`` shapes anyway — telemetry
    must not raise from auxiliary call sites."""
    from tools.conversations._render import count_rendered_conversations

    assert count_rendered_conversations(None) == 0
    assert count_rendered_conversations("") == 0
    assert count_rendered_conversations("no markers here") == 0
