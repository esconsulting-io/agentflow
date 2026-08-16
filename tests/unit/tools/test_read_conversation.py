"""Unit tests for ``read_conversation``."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import clear_context, set_agent_id, set_auth_principal
from framework.database.base import ConversationData, ConversationPartData
from framework.exceptions import ToolError
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.conversations import read_conversation as rc

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _set_full_user_agent_context():
    set_full_context_fixture(
        bearer_token=None, tenant_id="t1", user_id=canonical_test_user_id("u1"), agent_id="MainAgent"
    )
    yield
    clear_context()


@pytest.fixture(autouse=True)
def conversation_access_mock():
    with patch.object(rc, "verify_conversation_access", new=AsyncMock(return_value=True)) as mock:
        yield mock


def _make_conv(
    *, owner_user_id: str = canonical_test_user_id("u1"), agent_id: str | None = "MainAgent"
) -> ConversationData:
    now = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    return ConversationData(
        id="conv_abc",
        owner_user_id=owner_user_id,
        agent_id=agent_id,
        title="Renewal chat",
        created_at=now,
        updated_at=now,
    )


def _make_part(*, seq: int, part_type: str, content: str, tool_name: str | None = None) -> ConversationPartData:
    return ConversationPartData(
        id=f"part_{seq}",
        conversation_id="conv_abc",
        part_type=part_type,
        seq=seq,
        content=content,
        tool_name=tool_name,
    )


async def test_blank_conversation_id_raises():
    with pytest.raises(ToolError, match="target_conversation_id is required"):
        await rc.read_conversation("   ")


async def test_padded_conversation_id_raises_before_service(monkeypatch):
    async def fail_get_conversation(*_args, **_kwargs):
        raise AssertionError("service lookup should not run for padded conversation_id")

    monkeypatch.setattr(rc.ConversationService, "get_conversation", fail_get_conversation)

    with pytest.raises(ToolError, match="surrounding whitespace"):
        await rc.read_conversation(" conv_abc ")


async def test_oversized_conversation_id_raises_before_service(monkeypatch):
    async def fail_get_conversation(*_args, **_kwargs):
        raise AssertionError("service lookup should not run for invalid conversation_id")

    monkeypatch.setattr(rc.ConversationService, "get_conversation", fail_get_conversation)

    with pytest.raises(ToolError, match="target_conversation_id cannot exceed"):
        await rc.read_conversation("c" * (rc._MAX_CONVERSATION_ID_CHARS + 1))


async def test_read_conversation_schema_exposes_bounds():
    schema = rc.read_conversation.get().input_schema_openai
    assert schema["properties"]["target_conversation_id"]["maxLength"] == rc._MAX_CONVERSATION_ID_CHARS
    assert schema["properties"]["limit"]["maximum"] == rc._MAX_LIMIT
    # Optional int is emitted as ``type: ["integer", "null"]`` with its bound
    # on the same object, not as an ``anyOf`` branch.
    from_seq_schema = schema["properties"]["from_seq"]
    assert "integer" in from_seq_schema["type"]
    assert from_seq_schema["minimum"] == 0


async def test_missing_user_id_raises():
    set_auth_principal(None)
    set_agent_id("MainAgent")
    with pytest.raises(ToolError, match="user_id"):
        await rc.read_conversation("conv_abc")


async def test_missing_agent_id_raises():
    set_full_context_fixture(bearer_token=None, tenant_id="t1", user_id=canonical_test_user_id("u1"), agent_id=None)
    with pytest.raises(ToolError, match="agent_id"):
        await rc.read_conversation("conv_abc")


async def test_unknown_conversation_returns_opaque_not_found():
    with (
        patch.object(rc.ConversationService, "get_conversation", new=AsyncMock(return_value=None)),
        pytest.raises(ToolError) as exc_info,
    ):
        await rc.read_conversation("conv_unknown")
    # Don't leak which check failed.
    assert "Conversation not found" in str(exc_info.value)


async def test_access_denied_returns_opaque_not_found(conversation_access_mock):
    other_user_conv = _make_conv(owner_user_id="someone_else", agent_id="MainAgent")
    conversation_access_mock.return_value = False
    with (
        patch.object(rc.ConversationService, "get_conversation", new=AsyncMock(return_value=other_user_conv)),
        pytest.raises(ToolError) as exc_info,
    ):
        await rc.read_conversation("conv_abc")
    assert "Conversation not found" in str(exc_info.value)


async def test_shared_conversation_reads_when_grant_allows():
    shared_conv = _make_conv(owner_user_id="someone_else", agent_id="MainAgent")
    parts = [_make_part(seq=10, part_type="user", content="Shared context")]
    with (
        patch.object(rc.ConversationService, "get_conversation", new=AsyncMock(return_value=shared_conv)),
        patch.object(rc.ConversationService, "get_conversation_parts", new=AsyncMock(return_value=parts)),
    ):
        result = await rc.read_conversation("conv_abc")

    assert "[seq:10 | User] Shared context" in result


async def test_agent_id_mismatch_returns_identical_opaque_error():
    """An agent mismatch must surface the SAME error as a user mismatch — leaking
    "this conversation exists but isn't yours" defeats per-agent isolation."""
    sub_agent_conv = _make_conv(owner_user_id=canonical_test_user_id("u1"), agent_id="SubAgentX")
    with (
        patch.object(rc.ConversationService, "get_conversation", new=AsyncMock(return_value=sub_agent_conv)),
        pytest.raises(ToolError) as exc_info,
    ):
        await rc.read_conversation("conv_abc")
    assert "Conversation not found" in str(exc_info.value)


async def test_returns_parts_in_seq_order_with_end_marker_when_complete():
    conv = _make_conv()
    parts = [
        _make_part(seq=10, part_type="user", content="When does Acme renewal close?"),
        _make_part(seq=11, part_type="agent_text", content="Acme renewal closes 2026-09-30."),
    ]
    with (
        patch.object(rc.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(rc.ConversationService, "get_conversation_parts", new=AsyncMock(return_value=parts)),
    ):
        result = await rc.read_conversation("conv_abc")

    assert "[seq:10 | User] When does Acme renewal close?" in result
    assert "[seq:11 | Assistant] Acme renewal closes 2026-09-30." in result
    # End marker — no further pagination needed.
    assert result.rstrip().endswith("[end_of_conversation]")


async def test_more_available_emits_next_seq_hint():
    conv = _make_conv()
    # 3 rendered parts + 1 sentinel (limit+1) = caller sets limit=2.
    parts = [
        _make_part(seq=10, part_type="user", content="msg10"),
        _make_part(seq=11, part_type="agent_text", content="msg11"),
        _make_part(seq=12, part_type="user", content="msg12"),  # sentinel — not rendered
    ]
    with (
        patch.object(rc.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(rc.ConversationService, "get_conversation_parts", new=AsyncMock(return_value=parts)) as mock_parts,
    ):
        result = await rc.read_conversation("conv_abc", limit=2)

    # The DB should be asked for limit+1.
    _, kwargs = mock_parts.call_args
    assert kwargs["limit"] == 3
    # Only the first 2 parts render; next_seq points past the last rendered.
    assert "[seq:10 | User] msg10" in result
    assert "[seq:11 | Assistant] msg11" in result
    assert "[seq:12" not in result
    assert "[next_seq: 12]" in result


async def test_from_seq_translates_inclusive_to_strict_min_seq():
    """``from_seq=N`` means "include seq >= N". Because the DB layer treats
    ``min_seq`` as strict-greater (seq > min_seq), the tool subtracts 1 so
    the boundary part is included."""
    conv = _make_conv()
    with (
        patch.object(rc.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(rc.ConversationService, "get_conversation_parts", new=AsyncMock(return_value=[])) as mock_parts,
    ):
        await rc.read_conversation("conv_abc", from_seq=15, limit=10)

    _, kwargs = mock_parts.call_args
    assert kwargs["min_seq"] == 14


async def test_from_seq_zero_means_no_min_seq():
    """``from_seq=0`` and ``from_seq=None`` are equivalent — seq is non-negative
    so "include seq >= 0" is the same as "no constraint"."""
    conv = _make_conv()
    with (
        patch.object(rc.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(rc.ConversationService, "get_conversation_parts", new=AsyncMock(return_value=[])) as mock_parts,
    ):
        await rc.read_conversation("conv_abc", from_seq=0)

    _, kwargs = mock_parts.call_args
    assert kwargs["min_seq"] is None


async def test_from_seq_negative_raises_tool_error():
    """Negative ``from_seq`` is rejected loudly — silently coercing it would
    hide caller bugs."""
    conv = _make_conv()
    with (
        patch.object(rc.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        pytest.raises(ToolError, match="non-negative"),
    ):
        await rc.read_conversation("conv_abc", from_seq=-1)


async def test_from_seq_none_means_no_min_seq():
    conv = _make_conv()
    with (
        patch.object(rc.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(rc.ConversationService, "get_conversation_parts", new=AsyncMock(return_value=[])) as mock_parts,
    ):
        await rc.read_conversation("conv_abc", from_seq=None)

    _, kwargs = mock_parts.call_args
    assert kwargs["min_seq"] is None


async def test_limit_above_max_raises_tool_error():
    with pytest.raises(ToolError, match="limit must be an integer"):
        await rc.read_conversation("conv_abc", limit=5000)


async def test_limit_below_min_raises_tool_error():
    with pytest.raises(ToolError, match="limit must be an integer"):
        await rc.read_conversation("conv_abc", limit=0)


async def test_zero_parts_returns_end_marker_only():
    conv = _make_conv()
    with (
        patch.object(rc.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(rc.ConversationService, "get_conversation_parts", new=AsyncMock(return_value=[])),
    ):
        result = await rc.read_conversation("conv_abc")

    assert result == "[end_of_conversation]"


async def test_tool_request_and_response_render_as_tool_lines():
    conv = _make_conv()
    parts = [
        _make_part(seq=20, part_type="tool_request", content="", tool_name="lookup"),
        _make_part(seq=21, part_type="tool_response", content="Acme renewal=2026-09-30", tool_name="lookup"),
    ]
    # input_data is on the request row.
    parts[0].input_data = {"q": "renewal"}

    with (
        patch.object(rc.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(rc.ConversationService, "get_conversation_parts", new=AsyncMock(return_value=parts)),
    ):
        result = await rc.read_conversation("conv_abc")

    assert "[seq:20 | Tool:lookup]" in result
    assert "args=" in result
    assert "[seq:21 | ToolResult:lookup] Acme renewal=2026-09-30" in result


async def test_non_renderable_parts_advance_cursor_instead_of_looping():
    """A chunk of system_event/refinement_event parts must still advance the
    cursor — otherwise `from_seq=<last+1>` would loop forever on the same
    range."""
    conv = _make_conv()
    parts = [
        _make_part(seq=30, part_type="system_event", content="History summarized"),
        _make_part(seq=31, part_type="system_event", content="History summarized"),
        # Sentinel for "more available" — caller asks limit=2.
        _make_part(seq=32, part_type="user", content="next message"),
    ]
    with (
        patch.object(rc.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(rc.ConversationService, "get_conversation_parts", new=AsyncMock(return_value=parts)),
    ):
        result = await rc.read_conversation("conv_abc", limit=2)

    # Neither system_event renders, but the cursor must advance past them.
    assert "[seq:30" not in result
    assert "[seq:31" not in result
    assert "[next_seq: 32]" in result


async def test_char_cap_break_emits_next_seq_when_visible_parts_remain(monkeypatch):
    """The char-cap break must not lie about reaching the end of the conversation.

    When the rendered output hits ``MAX_CONTEXT_CHARS`` mid-slice, ``visible_parts``
    can still hold unrendered rows even though ``more_available`` is False
    (no DB sentinel beyond the slice). Falling through to ``[end_of_conversation]``
    would mislead the agent into believing it has read everything.
    """
    # Shrink the budget so a couple of small parts overflow cleanly.
    monkeypatch.setattr(rc, "MAX_CONTEXT_CHARS", 50)

    conv = _make_conv()
    # 4 parts, all renderable as "user" lines. The render width per part is
    # `[seq:NN | User] ` (16 chars) + content. With a 50-char budget the first
    # two parts (46 chars each + 1 separator) overshoot during the third part's
    # append, triggering the char-cap break with parts 3 and 4 still unrendered.
    parts = [
        _make_part(seq=10, part_type="user", content="x" * 30),
        _make_part(seq=11, part_type="user", content="x" * 30),
        _make_part(seq=12, part_type="user", content="x" * 30),
        _make_part(seq=13, part_type="user", content="x" * 30),
    ]
    with (
        patch.object(rc.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(rc.ConversationService, "get_conversation_parts", new=AsyncMock(return_value=parts)),
    ):
        result = await rc.read_conversation("conv_abc")

    # Char cap fires after the second part is appended (truncated). Cursor must
    # point at the next unrendered part, not pretend the conversation ended.
    assert "[end_of_conversation]" not in result
    assert "[next_seq: 12]" in result


async def test_char_cap_break_marker_exact_boundary_hit(monkeypatch):
    """When the rendered output exactly equals ``MAX_CONTEXT_CHARS`` and more
    visible parts remain, the marker must still be ``[next_seq: N]`` — the
    char-cap branch in the marker logic must take precedence over the
    ``[end_of_conversation]`` fallback."""
    # Rendered "[seq:10 | User] hello" is exactly 21 chars; with a 21-char
    # budget the first part fills it exactly, leaving p11/p12 unrendered.
    monkeypatch.setattr(rc, "MAX_CONTEXT_CHARS", 21)

    conv = _make_conv()
    parts = [
        _make_part(seq=10, part_type="user", content="hello"),
        _make_part(seq=11, part_type="user", content="world"),
        _make_part(seq=12, part_type="user", content="again"),
    ]
    with (
        patch.object(rc.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(rc.ConversationService, "get_conversation_parts", new=AsyncMock(return_value=parts)),
    ):
        result = await rc.read_conversation("conv_abc")

    assert "[end_of_conversation]" not in result
    assert "[next_seq: 11]" in result
    # The first part's content was fully consumed (no truncation).
    assert "[seq:10 | User] hello" in result


async def test_end_of_conversation_marker_when_all_parts_fit(monkeypatch):
    """Sanity-check the inverse: when every visible part renders without
    hitting the cap and no DB sentinel exists, the marker IS
    ``[end_of_conversation]``."""
    # Generous budget so all parts fit comfortably.
    monkeypatch.setattr(rc, "MAX_CONTEXT_CHARS", 10_000)

    conv = _make_conv()
    parts = [
        _make_part(seq=10, part_type="user", content="one"),
        _make_part(seq=11, part_type="agent_text", content="two"),
        _make_part(seq=12, part_type="user", content="three"),
    ]
    with (
        patch.object(rc.ConversationService, "get_conversation", new=AsyncMock(return_value=conv)),
        patch.object(rc.ConversationService, "get_conversation_parts", new=AsyncMock(return_value=parts)),
    ):
        result = await rc.read_conversation("conv_abc")

    assert "[next_seq:" not in result
    assert result.rstrip().endswith("[end_of_conversation]")
