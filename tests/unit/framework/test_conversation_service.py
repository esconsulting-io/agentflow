"""Unit tests for ``framework.services.conversation_service.ConversationService``."""

from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, call, patch

import pytest
from sqlalchemy.exc import IntegrityError

from framework.database.base import (
    AGENT_LAB_ORIGIN_TYPE,
    SYSTEM_EVENT_PART_TYPE,
    ConversationContextRefData,
    validate_conversation_grant_source,
    validate_conversation_grant_values,
)
from framework.services.agent_lab_conversations import (
    AGENT_LAB_METADATA_KEY,
    AGENT_LAB_RECORD_TYPE_KEY,
    AGENT_LAB_SESSION_RECORD_TYPE,
)
from framework.services.conversation_service import ConversationService

pytestmark = pytest.mark.unit


class _RecordingSession:
    def __init__(self) -> None:
        self.executes: list[tuple[str, dict[str, object]]] = []
        self.commits = 0

    async def execute(self, statement: object, params: dict[str, object]) -> None:
        self.executes.append((str(statement), params))

    async def commit(self) -> None:
        self.commits += 1


class _RecordingSessionContext:
    def __init__(self, session: _RecordingSession) -> None:
        self.session = session

    async def __aenter__(self) -> _RecordingSession:
        return self.session

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False


def _recording_database(session: _RecordingSession) -> SimpleNamespace:
    return SimpleNamespace(async_session_factory=lambda: _RecordingSessionContext(session))


@pytest.mark.asyncio
async def test_list_markers_for_conversations_uses_one_tenant_database_call() -> None:
    markers = [SimpleNamespace(id="marker-one"), SimpleNamespace(id="marker-two")]
    database = SimpleNamespace(list_conversation_markers_for_conversations=AsyncMock(return_value=markers))

    with patch("framework.services.conversation_service.get_database", AsyncMock(return_value=database)) as get_db:
        result = await ConversationService.list_markers_for_conversations(
            ["conv-one", "conv-two"],
            user_id="auth0|viewer",
            state="active",
            limit_per_conversation=200,
        )

    assert result == markers
    get_db.assert_awaited_once_with()
    database.list_conversation_markers_for_conversations.assert_awaited_once_with(
        ["conv-one", "conv-two"],
        user_id="auth0|viewer",
        kind=None,
        state="active",
        limit_per_conversation=200,
    )


def test_validate_conversation_grant_values_restricts_owner_and_tenant_write_access():
    assert validate_conversation_grant_values("tenant", "*", "viewer") == ("tenant", "*", "viewer")
    assert validate_conversation_grant_values("user", "auth0|alice", "editor") == (
        "user",
        "auth0|alice",
        "editor",
    )

    with pytest.raises(ValueError, match="grantee_type cannot include leading or trailing whitespace"):
        validate_conversation_grant_values(" tenant ", "*", "viewer")

    with pytest.raises(ValueError, match="grantee_id cannot include leading or trailing whitespace"):
        validate_conversation_grant_values("user", " auth0|alice ", "editor")

    with pytest.raises(ValueError, match="Owner grants are reserved"):
        validate_conversation_grant_values("user", "auth0|bob", "owner")

    with pytest.raises(ValueError, match="Tenant-wide grants must be viewer access"):
        validate_conversation_grant_values("tenant", "*", "editor")

    with pytest.raises(ValueError, match="Tenant-wide grants must use grantee_id"):
        validate_conversation_grant_values("tenant", "ignored", "viewer")


def test_validate_conversation_grant_values_bounds_db_backed_strings():
    with pytest.raises(ValueError, match="grantee_id cannot exceed 255 characters"):
        validate_conversation_grant_values("user", "x" * 256, "viewer")

    assert validate_conversation_grant_source("workflow") == "workflow"

    with pytest.raises(ValueError, match="grant_source cannot include leading or trailing whitespace"):
        validate_conversation_grant_source(" workflow ")

    with pytest.raises(ValueError, match="grant_source cannot exceed 64 characters"):
        validate_conversation_grant_source("x" * 65)


def test_build_context_ref_rows_keeps_canonical_metadata_only():
    refs = ConversationService._build_context_ref_rows(
        "conv_1",
        [
            {
                "ref_system": "slack",
                "ref_type": "user",
                "ref_id": "U123",
                "label": "Dana",
                "metadata": {"conversation_id": "D123", "conversation_type": "direct_message"},
            }
        ],
    )

    assert len(refs) == 1
    assert refs[0].conversation_id == "conv_1"
    assert refs[0].ref_system == "slack"
    assert refs[0].metadata == {"conversation_id": "D123", "conversation_type": "direct_message"}


def test_build_context_ref_rows_merges_duplicate_db_keys():
    refs = ConversationService._build_context_ref_rows(
        "conv_1",
        [
            {
                "ref_system": "syncly",
                "ref_type": "contact",
                "ref_id": "003123",
                "relationship": "primary",
                "metadata": {"account_id": "001123"},
            },
            {
                "ref_system": "syncly",
                "ref_type": "contact",
                "ref_id": "003123",
                "relationship": "primary",
                "label": "Ada Lovelace",
                "metadata": {"account_name": "Acme"},
            },
            {
                "ref_system": "syncly",
                "ref_type": "contact",
                "ref_id": "003123",
                "relationship": "related",
                "label": "Ada Lovelace",
            },
        ],
    )

    assert len(refs) == 2
    primary_ref = next(ref for ref in refs if ref.relationship == "primary")
    assert primary_ref.label == "Ada Lovelace"
    assert primary_ref.metadata == {"account_id": "001123", "account_name": "Acme"}


def test_build_context_ref_rows_treats_explicit_null_metadata_as_omitted():
    refs = ConversationService._build_context_ref_rows(
        "conv_1",
        [
            {
                "ref_system": "syncly",
                "ref_type": "account",
                "ref_id": "001123",
                "metadata": None,
            }
        ],
    )

    assert refs[0].metadata == {}


def test_build_context_ref_rows_rejects_non_object_metadata():
    with pytest.raises(ValueError, match="metadata must be a JSON object"):
        ConversationService._build_context_ref_rows(
            "conv_1",
            [
                {
                    "ref_system": "syncly",
                    "ref_type": "account",
                    "ref_id": "001123",
                    "metadata": [],
                }
            ],
        )


def test_build_rows_reject_unsupported_mapping_keys():
    with pytest.raises(ValueError, match="Conversation access grant contains unsupported keys"):
        ConversationService._build_access_grant_rows(
            "conv_1",
            [
                {
                    "id": "caller_supplied_id",
                    "grantee_type": "user",
                    "grantee_id": "auth0|alice",
                    "access_level": "viewer",
                    "grant_source": "conversation_access_share",
                }
            ],
        )

    with pytest.raises(ValueError, match="Conversation context ref contains unsupported keys"):
        ConversationService._build_context_ref_rows(
            "conv_1",
            [
                {
                    "id": "caller_supplied_id",
                    "ref_system": "syncly",
                    "ref_type": "account",
                    "ref_id": "acc_1",
                }
            ],
        )


@pytest.mark.asyncio
async def test_read_filter_services_default_viewer_to_user_id_for_access_level() -> None:
    db = AsyncMock()
    db.list_conversations.return_value = []
    db.count_conversations.return_value = 0
    db.count_conversation_inbox.return_value = {
        "all": 0,
        "read": 0,
        "unread": 0,
        "needs_approval": 0,
        "needs_reply": 0,
        "needs_review": 0,
    }

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        await ConversationService.list_conversations(user_id="auth0|alice", access_level="viewer")
        await ConversationService.count_conversations(user_id="auth0|alice", access_level="viewer")
        await ConversationService.count_conversation_inbox(user_id="auth0|alice", access_level="viewer", unread=True)

    for method_name in ("list_conversations", "count_conversations", "count_conversation_inbox"):
        call_kwargs = getattr(db, method_name).await_args.kwargs
        assert call_kwargs["user_id"] == "auth0|alice"
        assert call_kwargs["viewer_user_id"] == "auth0|alice"
        assert call_kwargs["attention_user_id"] == "auth0|alice"
        assert call_kwargs["access_level"] == "viewer"
    assert db.count_conversation_inbox.await_args.kwargs["unread"] is True


@pytest.mark.asyncio
async def test_update_conversation_can_change_agent() -> None:
    db = AsyncMock()
    updated = SimpleNamespace(id="conv_1", agent_id="agent_new")
    db.update_conversation.return_value = updated

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        result = await ConversationService.update_conversation("conv_1", agent_id="agent_new")

    assert result is updated
    db.update_conversation.assert_awaited_once_with("conv_1", {"agent_id": "agent_new"})


@pytest.mark.asyncio
async def test_read_filter_services_reject_distinct_attention_and_viewer_users() -> None:
    db = AsyncMock()
    db.list_conversations.return_value = []
    db.count_conversations.return_value = 0

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        for method in (ConversationService.list_conversations, ConversationService.count_conversations):
            with pytest.raises(ValueError, match="attention_user_id and viewer_user_id to match"):
                await method(
                    user_id="auth0|viewer",
                    attention_status="needs_review",
                    attention_user_id="auth0|reviewer",
                    access_level="viewer",
                    viewer_user_id="auth0|viewer",
                )

    db.list_conversations.assert_not_awaited()
    db.count_conversations.assert_not_awaited()


@pytest.mark.asyncio
async def test_count_conversation_inbox_rejects_distinct_attention_and_viewer_users() -> None:
    with pytest.raises(ValueError, match="attention_user_id and viewer_user_id to match"):
        await ConversationService.count_conversation_inbox(
            user_id="auth0|viewer",
            attention_user_id="auth0|reviewer",
            viewer_user_id="auth0|viewer",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("user_id", "expected_allow_tenant_scope"), [(None, True), ("auth0|alice", False)])
async def test_count_conversation_inbox_passes_explicit_tenant_scope_flag(
    user_id: str | None,
    expected_allow_tenant_scope: bool,
) -> None:
    db = AsyncMock()
    db.count_conversation_inbox.return_value = {
        "all": 0,
        "read": 0,
        "unread": 0,
        "needs_approval": 0,
        "needs_reply": 0,
        "needs_review": 0,
    }

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        await ConversationService.count_conversation_inbox(
            user_id=user_id,
            viewer_user_id="auth0|alice",
        )

    db.count_conversation_inbox.assert_awaited_once()
    assert db.count_conversation_inbox.await_args.kwargs["user_id"] == user_id
    assert db.count_conversation_inbox.await_args.kwargs["allow_tenant_scope"] is expected_allow_tenant_scope


@pytest.mark.asyncio
async def test_sync_context_refs_replaces_with_deduped_refs():
    db = AsyncMock()

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        await ConversationService.sync_context_refs(
            conversation_id="conv_1",
            context_refs=[
                ConversationContextRefData(
                    conversation_id="ignored",
                    ref_system="syncly",
                    ref_type="account",
                    ref_id="acc_1",
                    relationship="account",
                    metadata={"source": "first"},
                ),
                {
                    "ref_system": "syncly",
                    "ref_type": "account",
                    "ref_id": "acc_1",
                    "relationship": "account",
                    "label": "Acme",
                    "metadata": {"owner_id": "auth0|owner"},
                },
            ],
        )

    db.replace_conversation_context_refs.assert_awaited_once()
    assert db.replace_conversation_context_refs.await_args.args[0] == "conv_1"
    refs = db.replace_conversation_context_refs.await_args.args[1]
    assert len(refs) == 1
    ref = refs[0]
    assert ref.conversation_id == "conv_1"
    assert ref.label == "Acme"
    assert ref.metadata == {"source": "first", "owner_id": "auth0|owner"}


@pytest.mark.asyncio
async def test_sync_context_refs_keeps_empty_deduped_metadata_as_object():
    db = AsyncMock()

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        await ConversationService.sync_context_refs(
            conversation_id="conv_1",
            context_refs=[
                {
                    "ref_system": "syncly",
                    "ref_type": "account",
                    "ref_id": "acc_1",
                    "relationship": "account",
                },
                {
                    "ref_system": "syncly",
                    "ref_type": "account",
                    "ref_id": "acc_1",
                    "relationship": "account",
                },
            ],
        )

    refs = db.replace_conversation_context_refs.await_args.args[1]
    assert len(refs) == 1
    assert refs[0].metadata == {}


@pytest.mark.asyncio
async def test_reserve_conversation_part_seq_block_only_defaults_when_size_omitted():
    db = AsyncMock()
    db.reserve_conversation_part_seq_block.return_value = 7

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        await ConversationService.reserve_conversation_part_seq_block("conv_1")
        await ConversationService.reserve_conversation_part_seq_block("conv_1", block_size=0)

    assert db.reserve_conversation_part_seq_block.await_args_list[0].args == (
        "conv_1",
        ConversationService.DEFAULT_SEQ_BLOCK_SIZE,
    )
    assert db.reserve_conversation_part_seq_block.await_args_list[1].args == ("conv_1", 0)


@pytest.mark.asyncio
async def test_refresh_run_activity_uses_empty_update_to_refresh_updated_at():
    db = AsyncMock()
    db.update_conversation_run.return_value = SimpleNamespace(id="run_123")

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        result = await ConversationService.refresh_run_activity("run_123")

    assert result.id == "run_123"
    db.update_conversation_run.assert_awaited_once_with("run_123", {})


@pytest.mark.asyncio
async def test_guardrail_evaluation_transition_uses_database_compare_and_set():
    db = AsyncMock()
    db.update_conversation_run_guardrail_evaluation_if_status.return_value = SimpleNamespace(id="run_123")
    updates = {"status": "blocked_not_applied", "error_type": "GuardrailSettlementInterrupted"}

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        result = await ConversationService.update_guardrail_evaluation_if_status(
            "run_123",
            expected_status="block_pending",
            evaluation_updates=updates,
        )

    assert result.id == "run_123"
    db.update_conversation_run_guardrail_evaluation_if_status.assert_awaited_once_with(
        "run_123",
        expected_status="block_pending",
        evaluation_updates=updates,
    )


@pytest.mark.asyncio
async def test_update_run_rejects_non_object_metadata():
    with pytest.raises(ValueError, match="metadata must be a JSON object"):
        await ConversationService.update_run("run_123", metadata=[])  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_record_run_guardrail_evaluation_delegates_atomic_write():
    db = AsyncMock()
    payload = {"status": "allowed"}

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        await ConversationService.record_run_guardrail_evaluation(
            "run_123",
            "response_background",
            payload,
        )

    db.record_conversation_run_guardrail_evaluation.assert_awaited_once_with(
        "run_123",
        "response_background",
        payload,
    )


@pytest.mark.asyncio
async def test_set_last_response_id_rejects_repaired_tokens():
    with pytest.raises(ValueError, match="response_id cannot include leading or trailing whitespace"):
        await ConversationService.set_last_response_id("conv_1", " resp_123", "openai")

    with pytest.raises(ValueError, match="provider cannot include leading or trailing whitespace"):
        await ConversationService.set_last_response_id("conv_1", "resp_123", " openai")


def test_deserialize_last_response_state_ignores_malformed_stored_values():
    for value in (
        {"provider": " openai", "response_id": "resp_123"},
        {"provider": "openai", "response_id": " resp_123"},
        {"provider": "anthropic", "response_id": "resp_123"},
        {"provider": "openai", "response_id": ""},
    ):
        assert ConversationService._deserialize_last_response_state(value) is None


@pytest.mark.asyncio
async def test_create_marker_uses_empty_value_object_when_omitted():
    db = AsyncMock()
    db.create_conversation_marker.side_effect = lambda marker: marker

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        marker = await ConversationService.create_marker(
            conversation_id="conv_1",
            kind="needs_reply",
        )

    assert marker.value == {}


@pytest.mark.asyncio
async def test_create_marker_rejects_non_object_value():
    with pytest.raises(ValueError, match="value must be a JSON object"):
        await ConversationService.create_marker(
            conversation_id="conv_1",
            kind="needs_reply",
            value=[],  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_update_marker_rejects_non_object_value():
    with pytest.raises(ValueError, match="value must be a JSON object"):
        await ConversationService.update_marker(
            "marker_1",
            value=[],  # type: ignore[arg-type]
        )


@pytest.mark.asyncio
async def test_project_marker_and_run_status_executes_single_cte_write():
    session = _RecordingSession()
    db = _recording_database(session)
    notifications: list[tuple[str, int]] = []

    async def _notify(conversation_id: str) -> None:
        notifications.append((conversation_id, session.commits))

    with (
        patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)),
        patch("framework.services.conversation_service.notify_conversation_stream_changed", new=_notify),
    ):
        await ConversationService.project_marker_and_run_status(
            marker_id="marker_123",
            conversation_id="conv_123",
            user_id="auth0|u",
            kind="needs_approval",
            marker_state="active",
            run_id="run_123",
            run_status="waiting_for_user",
            source_type="approval_request",
            source_id="approval_123",
            value={"request_id": "approval_123"},
        )

    assert len(session.executes) == 1
    sql, params = session.executes[0]
    assert "WITH marker_write AS" in sql
    assert "run_write AS" in sql
    assert "ON CONFLICT (id) DO UPDATE" in sql
    assert "WHERE conversation_markers.conversation_id = EXCLUDED.conversation_id" in sql
    assert "AND conversation_markers.kind = EXCLUDED.kind" in sql
    assert "severity" not in sql
    assert "conversation_markers.value IS DISTINCT FROM EXCLUDED.value" in sql
    assert "WHERE CAST(:run_id AS text) IS NOT NULL" in sql
    assert "AND id = CAST(:run_id AS text)" in sql
    assert "AND conversation_id = :conversation_id" in sql
    assert params["marker_id"] == "marker_123"
    assert params["conversation_id"] == "conv_123"
    assert params["run_id"] == "run_123"
    assert params["run_status"] == "waiting_for_user"
    assert params["value_json"] == '{"request_id": "approval_123"}'
    assert session.commits == 1
    assert notifications == [("conv_123", 1)]


@pytest.mark.asyncio
async def test_project_marker_and_run_status_resolve_is_scoped_to_conversation_and_kind():
    session = _RecordingSession()
    db = _recording_database(session)

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        await ConversationService.project_marker_and_run_status(
            marker_id="marker_123",
            conversation_id="conv_123",
            kind="needs_reply",
            marker_state="resolved",
            run_id="run_123",
            run_status="running",
        )

    assert len(session.executes) == 1
    sql, params = session.executes[0]
    assert "WHERE id = :marker_id" in sql
    assert "AND conversation_id = :conversation_id" in sql
    assert "AND kind = :kind" in sql
    assert "WHERE CAST(:run_id AS text) IS NOT NULL" in sql
    assert "AND id = CAST(:run_id AS text)" in sql
    assert params["conversation_id"] == "conv_123"
    assert params["kind"] == "needs_reply"
    assert params["run_status"] == "running"
    assert session.commits == 1


@pytest.mark.asyncio
async def test_add_system_event_part_bumps_conversation_activity_when_updating_existing_part():
    db = AsyncMock()
    db.update_conversation_part.return_value = SimpleNamespace(id="ctx_1")

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        result = await ConversationService.add_system_event_part(
            conversation_id="conv_1",
            content="updated context",
            part_id="ctx_1",
            extra_metadata={"source": "artifact"},
        )

    assert result.id == "ctx_1"
    db.update_conversation_part.assert_awaited_once_with(
        "ctx_1",
        {
            "content": "updated context",
            "extra_metadata": {"source": "artifact"},
            "completed_at": ANY,
        },
        bump_conversation_activity=True,
    )
    db.create_conversation_part.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_system_event_part_rejects_empty_part_id():
    db = AsyncMock()

    with (
        patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)),
        pytest.raises(ValueError, match="part_id is required for system event parts"),
    ):
        await ConversationService.add_system_event_part(
            conversation_id="conv_1",
            content="<system_events>created</system_events>",
            part_id="",
        )

    db.update_conversation_part.assert_not_awaited()
    db.create_conversation_part.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_user_message_part_uses_empty_metadata_object_when_omitted():
    db = AsyncMock()
    db.create_conversation_part.side_effect = lambda part: part

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        part = await ConversationService.add_user_message_part(
            conversation_id="conv_1",
            content="hello",
            seq=1,
        )

    assert part.extra_metadata == {}


@pytest.mark.asyncio
async def test_add_user_message_part_with_attachments_uses_atomic_create():
    db = AsyncMock()
    db.create_conversation_part_with_attachments.side_effect = lambda part, _attachment_ids: part

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        part = await ConversationService.add_user_message_part(
            conversation_id="conv_1",
            content="hello",
            seq=1,
            part_id="msg_1",
            attachment_ids=["file_1", "file_2"],
        )

    assert part.id == "msg_1"
    db.create_conversation_part.assert_not_awaited()
    db.create_conversation_part_with_attachments.assert_awaited_once()
    assert db.create_conversation_part_with_attachments.await_args.args[1] == ["file_1", "file_2"]


@pytest.mark.asyncio
async def test_add_system_event_part_uses_empty_metadata_object_when_omitted():
    db = AsyncMock()
    db.update_conversation_part.return_value = SimpleNamespace(id="ctx_1")

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        await ConversationService.add_system_event_part(
            conversation_id="conv_1",
            content="updated context",
            part_id="ctx_1",
        )

    assert db.update_conversation_part.await_args.args[1]["extra_metadata"] == {}


@pytest.mark.asyncio
async def test_add_system_event_part_creates_system_event_part_type():
    db = AsyncMock()
    db.update_conversation_part.return_value = None
    db.create_conversation_part.side_effect = lambda part: part

    with (
        patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)),
        patch.object(ConversationService, "reserve_conversation_part_seq_block", new=AsyncMock(return_value=42)),
    ):
        result = await ConversationService.add_system_event_part(
            conversation_id="conv_1",
            content="<system_events>created</system_events>",
            part_id="ctx_1",
            extra_metadata={"trigger_type": "artifact_action"},
        )

    assert result.part_type == SYSTEM_EVENT_PART_TYPE
    assert result.seq == 42
    db.create_conversation_part.assert_awaited_once()


@pytest.mark.asyncio
async def test_add_system_event_part_repairs_stale_sequence_counter_on_seq_collision():
    class _UniqueViolation:
        pgcode = "23505"
        constraint_name = "idx_cp_conversation_seq"

    db = AsyncMock()
    db.update_conversation_part.return_value = None
    created_parts = []

    async def _create_conversation_part(part):
        created_parts.append(part)
        if len(created_parts) == 1:
            raise IntegrityError("insert conversation part", {}, _UniqueViolation())
        return part

    db.create_conversation_part.side_effect = _create_conversation_part

    with (
        patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)),
        patch.object(
            ConversationService,
            "reserve_conversation_part_seq_block",
            new=AsyncMock(side_effect=[2, 3]),
        ) as reserve_seq,
    ):
        result = await ConversationService.add_system_event_part(
            conversation_id="conv_1",
            content="<system_events>Goal completed</system_events>",
            part_id="goal_completed_1",
        )

    assert result.seq == 3
    assert [part.seq for part in created_parts] == [2, 3]
    assert reserve_seq.await_args_list == [
        call("conv_1", block_size=1),
        call("conv_1", block_size=1),
    ]
    db.repair_conversation_part_seq_counter.assert_awaited_once_with("conv_1")


@pytest.mark.asyncio
async def test_create_conversation_generates_opaque_server_id():
    """create_conversation never accepts a client-supplied id; the server picks ``conv_<uuid12>``."""
    db = AsyncMock()
    db.create_conversation.side_effect = lambda conversation: conversation

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        first = await ConversationService.create_conversation(owner_user_id="auth0|alice", title="t1")
        second = await ConversationService.create_conversation(owner_user_id="auth0|alice", title="t2")

    assert first.id.startswith("conv_") and len(first.id) == len("conv_") + 12
    assert second.id.startswith("conv_") and len(second.id) == len("conv_") + 12
    # No origin_id ⇒ no dedup ⇒ two ids must differ.
    assert first.id != second.id


@pytest.mark.asyncio
async def test_get_or_create_conversation_by_origin_returns_existing_match():
    """A second call with the same (owner_user_id, origin_type, origin_id) returns the same id."""
    existing = SimpleNamespace(
        id="conv_existing12",
        owner_user_id="auth0|alice",
        origin_type="system_chat",
        origin_id="2026-05-12",
    )
    db = AsyncMock()
    db.find_conversation_by_origin.return_value = existing

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        result, was_created = await ConversationService.get_or_create_conversation_by_origin(
            owner_user_id="auth0|alice",
            origin_type="system_chat",
            origin_id="2026-05-12",
        )

    assert result is existing
    assert was_created is False
    db.find_conversation_by_origin.assert_awaited_once_with(
        owner_user_id="auth0|alice",
        origin_type="system_chat",
        origin_id="2026-05-12",
    )
    db.create_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_or_create_conversation_by_origin_creates_when_no_match():
    """Missing dedup row triggers a normal create with a server-generated id."""
    db = AsyncMock()
    db.find_conversation_by_origin.return_value = None
    db.create_conversation.side_effect = lambda conversation: conversation

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        result, was_created = await ConversationService.get_or_create_conversation_by_origin(
            owner_user_id="auth0|alice",
            origin_type="system_chat",
            origin_id="2026-05-12",
        )

    assert was_created is True
    assert result.id.startswith("conv_")
    assert result.origin_type == "system_chat"
    assert result.origin_id == "2026-05-12"
    db.create_conversation.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_or_create_conversation_by_origin_recovers_from_integrity_race():
    """Two concurrent inserts: the loser catches IntegrityError and falls back to the winner."""
    existing = SimpleNamespace(id="conv_winner12", owner_user_id="auth0|alice", origin_type="system_chat")

    find_results = iter([None, existing])
    db = AsyncMock()
    db.find_conversation_by_origin.side_effect = lambda **_: next(find_results)
    db.create_conversation.side_effect = IntegrityError("INSERT", {}, Exception("dup"))

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        result, was_created = await ConversationService.get_or_create_conversation_by_origin(
            owner_user_id="auth0|alice",
            origin_type="system_chat",
            origin_id="2026-05-12",
        )

    assert result is existing
    assert was_created is False
    assert db.find_conversation_by_origin.await_count == 2


@pytest.mark.asyncio
async def test_get_or_create_conversation_by_origin_always_creates_when_origin_id_none():
    """No origin_id ⇒ no dedup lookup, always fresh insert."""
    db = AsyncMock()
    db.create_conversation.side_effect = lambda conversation: conversation

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        result, was_created = await ConversationService.get_or_create_conversation_by_origin(
            owner_user_id="auth0|alice",
            origin_type="user_chat",
            origin_id=None,
        )

    assert was_created is True
    assert result.id.startswith("conv_")
    db.find_conversation_by_origin.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_conversation_removes_agent_lab_children_before_parent():
    result_cache = AsyncMock()
    db = AsyncMock()
    db.get_conversation.return_value = SimpleNamespace(
        id="conv_lab",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata={
            AGENT_LAB_METADATA_KEY: {
                AGENT_LAB_RECORD_TYPE_KEY: AGENT_LAB_SESSION_RECORD_TYPE,
                "lanes": [
                    {"conversation_id": "conv_lane_a"},
                    {"conversation_id": "conv_lane_b"},
                    {"conversation_id": "conv_lane_a"},
                    {"conversation_id": "conv_lab"},
                    {"bad": "shape"},
                ],
            }
        },
    )
    db.delete_conversation.return_value = True

    with (
        patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)),
        patch("framework.tools.result_cache.get_result_cache", return_value=result_cache),
    ):
        deleted = await ConversationService.delete_conversation("conv_lab")

    assert deleted is True
    assert result_cache.clear_conversation.await_args_list == [
        call("conv_lane_a"),
        call("conv_lane_b"),
        call("conv_lab"),
    ]
    assert db.delete_conversation.await_args_list == [
        call("conv_lane_a"),
        call("conv_lane_b"),
        call("conv_lab"),
    ]


def test_agent_lab_child_cleanup_requires_session_record_type():
    conversation = SimpleNamespace(
        id="conv_lab",
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata={AGENT_LAB_METADATA_KEY: {"lanes": [{"conversation_id": "conv_lane_a"}]}},
    )

    assert ConversationService._agent_lab_child_conversation_ids(conversation) == []


@pytest.mark.asyncio
async def test_sync_managed_access_grants_reconciles_policy_without_touching_direct_shares():
    db = AsyncMock()

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        await ConversationService.sync_managed_access_grants(
            conversation_id="conv_1",
            access_grants=[
                {
                    "grantee_type": "user",
                    "grantee_id": "auth0|shared",
                    "access_level": "editor",
                    "grant_source": "conversation_access_share",
                },
                {
                    "grantee_type": "user",
                    "grantee_id": "auth0|shared",
                    "access_level": "viewer",
                    "grant_source": "conversation_access_share",
                },
                {
                    "grantee_type": "user",
                    "grantee_id": "auth0|direct",
                    "access_level": "viewer",
                    "grant_source": "conversation_access_share",
                },
            ],
            managed_sources=frozenset({"conversation_access_visibility", "conversation_access_share"}),
        )

    db.reconcile_managed_conversation_grants.assert_awaited_once()
    conversation_id, desired = db.reconcile_managed_conversation_grants.await_args.args
    assert conversation_id == "conv_1"
    assert [(grant.grantee_id, grant.access_level) for grant in desired] == [
        ("auth0|shared", "editor"),
        ("auth0|direct", "viewer"),
    ]
    assert db.reconcile_managed_conversation_grants.await_args.kwargs["managed_sources"] == {
        "conversation_access_share",
        "conversation_access_visibility",
    }
    db.list_conversation_grants.assert_not_awaited()
    db.revoke_conversation_grant.assert_not_awaited()
    db.upsert_conversation_grant.assert_not_awaited()
