import asyncio
from collections import OrderedDict
import contextlib
from datetime import datetime, timezone
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agentflow_core.context.tool_context import build_internal_proxy_principal
from agentflow_core.database.base import ConversationPartData, ConversationPartType, MemoryData
from agentflow_core.maintenance_progress import PendingMaintenance
from agentflow_core.memory import sleep_time
from agentflow_core.memory.memory_service import MAX_MEMORY_OPERATIONS, MemoryOperation
from agentflow_core.memory.prompt_memory import MemoryScopePartition
from agentflow_core.memory.sleep_time import (
    _MAX_TRACKED_CONVERSATIONS,
    _build_memory_operation_schema,
    _format_current_memories,
    _format_parts,
    _lru_touch,
    _parse_memory_operations,
    _resolve_agent_label,
    _schedule_counter,
    _scope_tag,
    schedule_memory_creation,
)
from agentflow_core.model_requests.response_formats import (
    JsonSchemaResponseValidationError,
    validate_json_schema_response,
    validate_strict_json_schema_response_format,
)
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.settings import user_settings_fixture

pytestmark = pytest.mark.usefixtures("mini_model_policy_for_tenant_a")


# Persistence is a real ownership boundary; PostgreSQL semantics are tested in integration.
_last_creation_seq = {}

TEST_MEMORY_ID = "00000000-0000-4000-8000-000000000001"
TEST_AGENT_MEMORY_ID = "00000000-0000-4000-8000-000000000002"
TEST_NEW_MEMORY_ID = "00000000-0000-4000-8000-000000000003"


@pytest.fixture(autouse=True)
def _part_store(monkeypatch):
    monkeypatch.setattr(sleep_time, "ConversationPartReadStore", lambda owner: owner)


def _set_memory_learning(monkeypatch, *enabled: bool) -> None:
    """The user's stored ``memoryLearningEnabled``; several values answer successive reads."""
    documents = [user_settings_fixture({"capabilities": {"memoryLearningEnabled": value}}) for value in enabled]
    reads = AsyncMock(side_effect=documents) if len(documents) > 1 else AsyncMock(return_value=documents[0])
    monkeypatch.setattr(sleep_time.SettingsReader, "get_settings", lambda _self, _user_id: reads())


@contextlib.contextmanager
def _no_archival_candidates(on_embed=None):
    """Archival recall finds nothing: the slice is embedded (``on_embed`` sees that call) and every scope is empty.

    Yields the ``select_archival_candidates`` mock, one call per scope searched.
    """

    async def _embed(_query, *, model, on_provider_dispatch):
        _ = (model, on_provider_dispatch)
        if on_embed is not None:
            await on_embed()
        return [0.0]

    select_candidates = AsyncMock(return_value=[])
    with (
        patch.object(sleep_time, "resolve_memory_embedding_model", new=AsyncMock(return_value="test-embedding")),
        patch.object(sleep_time, "embed_memory_query", new=_embed),
        patch.object(sleep_time, "select_archival_candidates", new=select_candidates),
    ):
        yield select_candidates


def _install_no_archival_candidates(monkeypatch) -> None:
    """``_no_archival_candidates`` for the rest of the test."""

    async def _embed(_query, *, model, on_provider_dispatch):
        _ = (model, on_provider_dispatch)
        return [0.0]

    monkeypatch.setattr(sleep_time, "resolve_memory_embedding_model", AsyncMock(return_value="test-embedding"))
    monkeypatch.setattr(sleep_time, "embed_memory_query", _embed)
    monkeypatch.setattr(sleep_time, "select_archival_candidates", AsyncMock(return_value=[]))


def _part(part_type: ConversationPartType, content: str | None = None, *, seq: int = 0) -> ConversationPartData:
    return ConversationPartData(
        id=f"memory_part_{seq}",
        conversation_id="memory-unit-conversation",
        part_type=part_type,
        content=content,
        seq=seq,
    )


def _memory(
    id: str = TEST_MEMORY_ID,
    content: str = "prefers concise replies",
    *,
    scope: str = "user",
    agent_id: str | None = None,
    kind: str = "core",
    valid_until: datetime | None = None,
) -> MemoryData:
    return MemoryData(
        id=id,
        owner_user_id="u1",
        scope=scope,
        agent_id=agent_id,
        kind=kind,
        content=content,
        valid_until=valid_until,
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
    )


def _llm_response(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])


def _conversation_parts(n: int = 6, *, start_seq: int = 0) -> list[ConversationPartData]:
    return [_part("user" if i % 2 == 0 else "agent_text", f"msg {i}", seq=start_seq + i) for i in range(n)]


def test_format_parts_filters_and_windows():
    parts = [
        _part("user", "Hello"),
        _part("tool_request", '{"name": "search"}'),
        _part("tool_response", '{"results": []}'),
        _part("sub_agent_request", "delegate"),
        _part("system_event", "summary"),
        _part("agent_text", "Here you go"),
        _part("user", None),
    ]
    result = _format_parts(parts)
    assert "user: Hello" in result
    assert "agent: Here you go" in result
    assert "tool_request" not in result
    assert "system_event" not in result
    assert result.count("user:") == 1


def test_format_parts_returns_empty_for_filtered_parts():
    assert _format_parts([_part("tool_request", "ignored")]) == ""


def test_format_parts_preserves_decision_after_old_character_cutoff(monkeypatch):
    monkeypatch.setattr(sleep_time, "count_local_tokens", lambda *, text, **_kwargs: max(1, len(text) // 4))
    long_message = ("background " * 80) + "DECISION: launch the Zeta pilot on 2026-07-20."

    result = _format_parts([_part("user", long_message), _part("agent_text", "Confirmed.")])

    assert "DECISION: launch the Zeta pilot on 2026-07-20." in result
    assert len(long_message) > 500


def test_format_parts_uses_token_budget_and_keeps_oversized_message_tail(monkeypatch):
    monkeypatch.setattr(sleep_time, "SLEEP_TIME_TRANSCRIPT_TOKEN_BUDGET", 80)
    monkeypatch.setattr(sleep_time, "count_local_tokens", lambda *, text, **_kwargs: len(text))
    long_message = "context-" * 40 + "DECISION-END"

    result = _format_parts([_part("user", long_message)])

    assert sleep_time._TRANSCRIPT_OMISSION_MARKER.strip() in result
    assert result.endswith("DECISION-END")
    assert len(result) <= 80


def test_format_parts_keeps_a_shorter_than_100k_transcript_intact(monkeypatch):
    monkeypatch.setattr(sleep_time, "count_local_tokens", lambda *, text, **_kwargs: len(text))
    content = "x" * 20_000

    result = _format_parts([_part("user", content)])

    assert result == f"user: {content}"


def test_select_review_parts_keeps_the_oldest_bounded_prefix(monkeypatch):
    monkeypatch.setattr(sleep_time, "SLEEP_TIME_TRANSCRIPT_TOKEN_BUDGET", 70)
    monkeypatch.setattr(sleep_time, "count_local_tokens", lambda *, text, **_kwargs: len(text))
    parts = [
        _part("user", "a" * 20, seq=7),
        _part("agent_text", "b" * 20, seq=8),
        _part("user", "c" * 20, seq=9),
        _part("agent_text", "d" * 20, seq=10),
    ]

    selected, processed_seq = sleep_time._select_review_parts(parts)

    assert [part.seq for part in selected] == [7, 8]
    assert processed_seq == 8
    assert "a" * 20 in sleep_time._format_parts(selected)
    assert "d" * 20 not in sleep_time._format_parts(selected)


def test_select_review_parts_does_not_checkpoint_part_after_exhausted_budget(monkeypatch):
    monkeypatch.setattr(sleep_time, "SLEEP_TIME_TRANSCRIPT_TOKEN_BUDGET", 26)
    monkeypatch.setattr(sleep_time, "count_local_tokens", lambda *, text, **_kwargs: len(text))
    parts = [_part("user", "a" * 20, seq=7), _part("agent_text", "b", seq=8)]

    selected, processed_seq = sleep_time._select_review_parts(parts)

    assert [part.seq for part in selected] == [7]
    assert processed_seq == 7


def test_select_review_parts_checkpoints_an_oversized_first_part(monkeypatch):
    monkeypatch.setattr(sleep_time, "SLEEP_TIME_TRANSCRIPT_TOKEN_BUDGET", 80)
    monkeypatch.setattr(sleep_time, "count_local_tokens", lambda *, text, **_kwargs: len(text))
    long_message = "context-" * 40 + "DECISION-END"
    parts = [_part("user", long_message, seq=7), _part("agent_text", "after", seq=8)]

    selected, processed_seq = sleep_time._select_review_parts(parts)

    assert [part.seq for part in selected] == [7]
    assert processed_seq == 7
    rendered = sleep_time._format_parts(selected)
    assert sleep_time._TRANSCRIPT_OMISSION_MARKER.strip() in rendered
    assert rendered.endswith("DECISION-END")


@pytest.mark.asyncio
async def test_select_archival_candidates_bounds_embedding_query(monkeypatch):
    monkeypatch.setattr(sleep_time, "ARCHIVAL_QUERY_TOKEN_BUDGET", 100)
    monkeypatch.setattr(sleep_time, "count_local_tokens", lambda *, text, **_kwargs: len(text))
    embed_mock = AsyncMock(return_value=[0.1, 0.2])
    select_mock = AsyncMock(return_value=[])
    monkeypatch.setattr("agentflow_core.memory.sleep_time.embed_memory_query", embed_mock)
    monkeypatch.setattr("agentflow_core.memory.sleep_time.select_archival_candidates", select_mock)

    dispatches = []
    await sleep_time._select_archival_candidates(
        "u1", "x" * 200, agent_id=None, on_provider_dispatch=lambda: dispatches.append(None)
    )

    embedding_query = embed_mock.await_args.args[0]
    assert len(embedding_query) <= 100
    assert sleep_time._TRANSCRIPT_OMISSION_MARKER.strip() in embedding_query
    assert dispatches == []  # A cache hit returns without invoking the service's provider boundary.
    select_mock.assert_awaited_once_with(
        "u1",
        [0.1, 0.2],
        query_embedding_model="openai/text-embedding-3-small",
        scope="user",
        limit=sleep_time.ARCHIVAL_CANDIDATE_LIMIT,
        partition=None,
    )


def test_count_transcript_tokens_surfaces_unavailable_counter(monkeypatch):
    monkeypatch.setattr("agentflow_core.memory.sleep_time.count_local_tokens", lambda **_kwargs: 0)

    with pytest.raises(RuntimeError, match="token counting is unavailable"):
        sleep_time._count_transcript_tokens("important transcript")


def test_schedule_counter_evicts_at_cap():
    _schedule_counter.clear()
    for i in range(_MAX_TRACKED_CONVERSATIONS + 1):
        _schedule_counter[f"c{i}"] = 1

    _lru_touch(_schedule_counter, "new", 1)

    assert len(_schedule_counter) <= _MAX_TRACKED_CONVERSATIONS
    assert "new" in _schedule_counter
    assert "c0" not in _schedule_counter
    _schedule_counter.clear()


def test_scope_tag_values():
    assert _scope_tag(True, False) == "scope:user"
    assert _scope_tag(False, True) == "scope:agent"
    assert _scope_tag(True, True) == "scope:both"
    assert _scope_tag(False, False) is None


@pytest.mark.asyncio
async def test_resolve_agent_label_returns_name_from_db(monkeypatch):
    monkeypatch.setattr("agentflow_core.memory.sleep_time.AgentDefinitionStore", lambda db: db)
    db = SimpleNamespace(get_agent=AsyncMock(return_value=SimpleNamespace(name="EmailsAgent")))
    label = await _resolve_agent_label(db, "agent-123")
    assert label == "EmailsAgent"
    db.get_agent.assert_awaited_once_with("agent-123")


@pytest.mark.asyncio
async def test_resolve_agent_label_falls_back_when_missing(monkeypatch):
    monkeypatch.setattr("agentflow_core.memory.sleep_time.AgentDefinitionStore", lambda db: db)
    db = SimpleNamespace(get_agent=AsyncMock(return_value=None))
    assert await _resolve_agent_label(db, "agent-missing") == "agent-missing"


def test_parse_memory_operations_rejects_output_above_safe_cap():
    operation = {
        "action": "add",
        "memory_number": None,
        "scope": "user",
        "agent_id": None,
        "kind": "core",
        "content": "durable fact",
        "valid_until": None,
        "set_valid_until": False,
    }
    schema = _build_memory_operation_schema([], active_agent_id=None)
    validate_json_schema_response(json.dumps({"operations": [operation] * MAX_MEMORY_OPERATIONS}), schema)
    with pytest.raises(JsonSchemaResponseValidationError, match="maxItems"):
        validate_json_schema_response(json.dumps({"operations": [operation] * (MAX_MEMORY_OPERATIONS + 1)}), schema)

    with pytest.raises(ValueError, match="operations cannot exceed 20 items"):
        _parse_memory_operations(
            {"operations": [operation] * (MAX_MEMORY_OPERATIONS + 1)},
            current_memories=[],
            active_agent_id=None,
        )


def test_format_current_memories_includes_row_identity():
    rendered = _format_current_memories([_memory(TEST_MEMORY_ID, "prefers concise replies")])
    assert "memory_number=1" in rendered
    assert TEST_MEMORY_ID not in rendered
    assert "scope=user" in rendered
    assert "kind=core" in rendered
    assert '"prefers concise replies"' in rendered


def test_parse_memory_operations_validates_agent_scope():
    payload = {
        "operations": [
            {
                "action": "add",
                "memory_number": None,
                "scope": "agent",
                "agent_id": "agent-x",
                "kind": "core",
                "content": "Use shorter replies in this agent.",
                "valid_until": None,
                "set_valid_until": False,
            }
        ]
    }
    operations = _parse_memory_operations(payload, current_memories=[], active_agent_id="agent-x")
    assert operations == [
        MemoryOperation(
            action="add",
            id=None,
            scope="agent",
            agent_id="agent-x",
            kind="core",
            content="Use shorter replies in this agent.",
        )
    ]

    with pytest.raises(ValueError, match="must match the active agent"):
        _parse_memory_operations(payload, current_memories=[], active_agent_id="agent-y")


def test_parse_memory_operations_requires_valid_until_field():
    payload = {
        "operations": [
            {
                "action": "add",
                "memory_number": None,
                "scope": "user",
                "agent_id": None,
                "kind": "archival",
                "content": "The launch is temporary.",
                "set_valid_until": False,
            }
        ]
    }

    with pytest.raises(ValueError, match="valid_until is required"):
        _parse_memory_operations(payload, current_memories=[], active_agent_id=None)


def test_parse_memory_operations_converts_aware_valid_until_to_utc():
    payload = {
        "operations": [
            {
                "action": "add",
                "memory_number": None,
                "scope": "user",
                "agent_id": None,
                "kind": "archival",
                "content": "The launch is temporary.",
                "valid_until": "2026-08-01T12:00:00-04:00",
                "set_valid_until": False,
            }
        ]
    }

    operations = _parse_memory_operations(payload, current_memories=[], active_agent_id=None)

    assert operations[0].valid_until == datetime(2026, 8, 1, 16, tzinfo=timezone.utc)


def test_format_current_memories_emits_parseable_utc_valid_until():
    rendered = _format_current_memories(
        [_memory(kind="archival", valid_until=datetime(2026, 8, 1, 12, tzinfo=timezone.utc))]
    )
    serialized_valid_until = rendered.split("valid_until=", 1)[1].split(";", 1)[0]
    valid_until = json.loads(serialized_valid_until)

    assert valid_until == "2026-08-01T12:00:00+00:00"
    operations = _parse_memory_operations(
        {
            "operations": [
                {
                    "action": "update",
                    "memory_number": 1,
                    "scope": "user",
                    "agent_id": None,
                    "kind": None,
                    "content": "The launch is temporary.",
                    "valid_until": valid_until,
                    "set_valid_until": True,
                }
            ]
        },
        current_memories=[_memory(kind="archival", valid_until=datetime(2026, 8, 1, 12, tzinfo=timezone.utc))],
        active_agent_id=None,
    )

    assert operations[0].valid_until == datetime(2026, 8, 1, 12, tzinfo=timezone.utc)


def test_parse_memory_operations_rejects_naive_valid_until():
    payload = {
        "operations": [
            {
                "action": "add",
                "memory_number": None,
                "scope": "user",
                "agent_id": None,
                "kind": "archival",
                "content": "The launch is temporary.",
                "valid_until": "2026-08-01T12:00:00",
                "set_valid_until": False,
            }
        ]
    }

    with pytest.raises(ValueError, match="must include a timezone"):
        _parse_memory_operations(payload, current_memories=[], active_agent_id=None)


@pytest.mark.parametrize(
    ("field", "value", "match"),
    [
        ("content", "delete this", "delete content must be null"),
        ("kind", "core", "delete kind must be null"),
    ],
)
def test_parse_memory_operations_rejects_malformed_delete_payload(field, value, match):
    operation = {
        "action": "delete",
        "memory_number": 1,
        "scope": "user",
        "agent_id": None,
        "kind": None,
        "content": None,
        "valid_until": None,
        "set_valid_until": False,
    }
    operation[field] = value
    schema = _build_memory_operation_schema([_memory()], active_agent_id=None)
    with pytest.raises(JsonSchemaResponseValidationError):
        validate_json_schema_response(json.dumps({"operations": [operation]}), schema)

    with pytest.raises(ValueError, match=match):
        _parse_memory_operations({"operations": [operation]}, current_memories=[_memory()], active_agent_id=None)


def _review_operation(action: str, *, memory_number: int | None = 1, **changes) -> dict:
    operation = {
        "action": action,
        "memory_number": memory_number,
        "scope": "user",
        "agent_id": None,
        "kind": None,
        "content": None,
        "valid_until": None,
        "set_valid_until": False,
    }
    operation.update(changes)
    return operation


async def _review_llm_operations(monkeypatch, operations, memories, *, active_agent_id=None):
    apply_mock = AsyncMock(return_value=[])
    outcomes = []
    llm_mock = AsyncMock(return_value=_llm_response({"operations": operations}))
    _set_memory_learning(monkeypatch, True)
    monkeypatch.setattr("agentflow_core.memory.sleep_time.apply_memory_operations", apply_mock)
    monkeypatch.setattr(
        "agentflow_core.utils.service_registry.ServiceRegistry.get",
        lambda _name: SimpleNamespace(create_chat_completion=llm_mock),
    )
    await sleep_time._run_sleep_time_creation(
        conversation_id="review-conversation",
        user_id="u1",
        outcome=lambda name, **_fields: outcomes.append(name),
        prompt=_format_current_memories(memories),
        current_memories=memories,
        active_agent_id=active_agent_id,
        on_provider_dispatch=lambda: None,
        partition=MemoryScopePartition(None),
    )
    return apply_mock, llm_mock.await_args.kwargs["response_format"], outcomes


@pytest.mark.asyncio
@pytest.mark.parametrize("scope, agent_id", [("user", None), ("agent", "agent-x")])
async def test_generated_delete_is_valid_and_applied_to_reviewed_memory(monkeypatch, scope, agent_id):
    operation = _review_operation("delete", scope=scope, agent_id=agent_id)
    reviewed_memory = _memory(scope=scope, agent_id=agent_id)

    apply_mock, schema, outcomes = await _review_llm_operations(
        monkeypatch, [operation], [reviewed_memory], active_agent_id=agent_id
    )

    validate_strict_json_schema_response_format(schema)
    validate_json_schema_response(json.dumps({"operations": [operation]}), schema)
    apply_mock.assert_awaited_once()
    assert apply_mock.await_args.args[1] == [
        MemoryOperation(
            action="delete",
            id=TEST_MEMORY_ID,
            expected_updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            scope=scope,
            agent_id=agent_id,
        )
    ]
    assert outcomes == ["updated"]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["update", "delete"])
@pytest.mark.parametrize(
    "target_scope, target_agent_id, returned_scope, returned_agent_id, returned_memory_number",
    [
        ("user", None, "user", None, 3),
        ("user", None, "agent", "agent-x", 1),
        ("agent", "agent-x", "user", None, 1),
        ("agent", "agent-other", "agent", "agent-x", 1),
    ],
)
async def test_unreviewed_or_wrong_scope_target_never_reaches_apply(
    monkeypatch, action, target_scope, target_agent_id, returned_scope, returned_agent_id, returned_memory_number
):
    operation = _review_operation(
        action,
        memory_number=returned_memory_number,
        scope=returned_scope,
        agent_id=returned_agent_id,
        content="Corrected fact." if action == "update" else None,
    )
    apply_mock, schema, outcomes = await _review_llm_operations(
        monkeypatch,
        [_review_operation("add", memory_number=None, kind="core", content="New durable preference."), operation],
        [
            _memory(scope=target_scope, agent_id=target_agent_id),
            _memory(
                TEST_AGENT_MEMORY_ID,
                scope="agent" if target_scope == "user" else "user",
                agent_id="agent-x" if target_scope == "user" else None,
            ),
        ],
        active_agent_id="agent-x",
    )

    if returned_memory_number > 2 or target_agent_id == "agent-other":
        with pytest.raises(JsonSchemaResponseValidationError):
            validate_json_schema_response(json.dumps({"operations": [operation]}), schema)
    else:
        validate_json_schema_response(json.dumps({"operations": [operation]}), schema)
    apply_mock.assert_not_awaited()
    assert outcomes == ["skipped_malformed"]


@pytest.mark.parametrize("action", ["update", "delete"])
def test_schema_without_candidates_rejects_destructive_operations(action):
    schema = _build_memory_operation_schema([], active_agent_id=None)
    validate_strict_json_schema_response_format(schema)
    operation = _review_operation(action, content="Replacement fact." if action == "update" else None)

    with pytest.raises(JsonSchemaResponseValidationError):
        validate_json_schema_response(json.dumps({"operations": [operation]}), schema)
    addition = _review_operation("add", memory_number=None, kind="archival", content="Durable fact.")
    validate_json_schema_response(json.dumps({"operations": [addition]}), schema)


@pytest.mark.asyncio
async def test_large_review_uses_bounded_schema_and_maps_all_memory_numbers(monkeypatch):
    memories = [
        _memory(f"00000000-0000-4000-8000-{number:012d}", f"Durable fact {number}.") for number in range(1, 351)
    ]
    operations = [
        _review_operation("update", memory_number=1, content="The corrected first fact."),
        _review_operation("delete", memory_number=350),
    ]

    apply_mock, schema, outcomes = await _review_llm_operations(monkeypatch, operations, memories)

    validate_strict_json_schema_response_format(schema)
    validate_json_schema_response(json.dumps({"operations": operations}), schema)
    assert [operation.id for operation in apply_mock.await_args.args[1]] == [memories[0].id, memories[-1].id]
    assert outcomes == ["updated"]
    rendered = _format_current_memories(memories)
    assert rendered.count("memory_number=") == 350
    assert "memory_number=350;" in rendered
    assert all(memory.id not in rendered for memory in memories)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["update", "delete"])
@pytest.mark.parametrize("memory_number", [True, False, 1.0, "1", None, 0, -1, 2])
async def test_invalid_memory_number_never_reaches_apply(monkeypatch, action, memory_number):
    operation = _review_operation(
        action, memory_number=memory_number, content="Corrected fact." if action == "update" else None
    )

    apply_mock, _schema, outcomes = await _review_llm_operations(monkeypatch, [operation], [_memory()])

    apply_mock.assert_not_awaited()
    assert outcomes == ["skipped_malformed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "set_valid_until, valid_until, expected_until",
    [
        (False, None, None),
        (True, None, None),
        (True, "2026-08-01T12:00:00+00:00", datetime(2026, 8, 1, 12, tzinfo=timezone.utc)),
    ],
)
async def test_update_preserves_expiry_unless_explicitly_changed(
    monkeypatch, set_valid_until, valid_until, expected_until
):
    operation = _review_operation(
        "update", content="The revised launch plan.", set_valid_until=set_valid_until, valid_until=valid_until
    )
    apply_mock, schema, outcomes = await _review_llm_operations(
        monkeypatch, [operation], [_memory(kind="archival", valid_until=datetime(2026, 7, 20))]
    )

    validate_json_schema_response(json.dumps({"operations": [operation]}), schema)
    apply_mock.assert_awaited_once()
    parsed = apply_mock.await_args.args[1][0]
    assert parsed.set_valid_until is set_valid_until
    assert parsed.valid_until == expected_until
    assert outcomes == ["updated"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"set_valid_until": "false"},
        {"set_valid_until": 0},
        {"valid_until": "2026-08-01T12:00:00+00:00", "set_valid_until": False},
    ],
)
async def test_invalid_update_expiry_never_reaches_apply(monkeypatch, changes):
    operation = _review_operation("update", content="Revised launch plan.", **changes)

    apply_mock, schema, outcomes = await _review_llm_operations(monkeypatch, [operation], [_memory(kind="archival")])

    with pytest.raises(JsonSchemaResponseValidationError):
        validate_json_schema_response(json.dumps({"operations": [operation]}), schema)
    apply_mock.assert_not_awaited()
    assert outcomes == ["skipped_malformed"]


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    # Most tests exercise the maintenance workflow itself. Opt them in
    # explicitly so the production default remains fail-closed.
    monkeypatch.setattr(sleep_time.settings, "AGENTFLOW_SLEEP_TIME_ENABLED", True)
    _schedule_counter.clear()
    _last_creation_seq.clear()
    sleep_time._local.reset()
    yield
    _schedule_counter.clear()
    _last_creation_seq.clear()
    sleep_time._local.reset()


def _patch_sleep_time_runtime(
    monkeypatch,
    *,
    captured_coros: list,
    scope_partition_key: str | None = None,
    reenrollment_flags: list[bool] | None = None,
) -> None:
    def _capture(coro, *, description, on_error=None):  # noqa: ARG001
        captured_coros.append(coro)
        return None

    async def _no_sleep(_seconds):
        return None

    from uuid import uuid4

    from agentflow_core.maintenance_progress import MaintenanceClaim

    wiki_progress = {}

    async def claim(conversation, _user, operation, *, allow_fresh_owner_activity=False):
        assert isinstance(allow_fresh_owner_activity, bool)
        if reenrollment_flags is not None:
            reenrollment_flags.append(allow_fresh_owner_activity)
        progress = _last_creation_seq if operation == "memory" else wiki_progress
        return MaintenanceClaim(
            conversation_id=conversation,
            operation=operation,
            token=uuid4(),
            after_seq=progress.get(conversation, -1),
            through_seq=999999,
            user_id=_user,
            scope_partition_key=scope_partition_key,
        )

    async def finish(claim, *, completed_seq, outcome):
        if completed_seq is not None:
            progress = _last_creation_seq if claim.operation == "memory" else wiki_progress
            progress[claim.conversation_id] = completed_seq
        return True

    async def prepare(claim, *, reviewed_parts):
        return claim

    async def abandon(claim, *, outcome):
        return await finish(claim, completed_seq=None, outcome=outcome)

    monkeypatch.setattr(sleep_time, "abandon_maintenance_safely", abandon)
    monkeypatch.setattr(sleep_time, "prepare_maintenance", prepare)
    monkeypatch.setattr(sleep_time, "claim_maintenance", claim)
    monkeypatch.setattr(sleep_time, "finish_maintenance", finish)
    monkeypatch.setattr(sleep_time, "record_maintenance_application", AsyncMock(return_value=True))
    monkeypatch.setattr(sleep_time, "has_claimable_maintenance", AsyncMock(return_value=False))

    monkeypatch.setattr(sleep_time, "fire_and_forget", _capture)
    monkeypatch.setattr(sleep_time.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(sleep_time, "get_shared_redis", AsyncMock(return_value=None))
    _set_memory_learning(monkeypatch, True)
    monkeypatch.setattr(sleep_time, "get_tenant_id", lambda: "tenant-1")
    monkeypatch.setattr(sleep_time, "run_sleep_time_wiki_curation", AsyncMock())
    monkeypatch.setattr(sleep_time, "validate_memory_embedding_pricing", AsyncMock())
    monkeypatch.setattr(
        "agentflow_core.memory.sleep_time.build_internal_proxy_principal",
        lambda **_kwargs: object(),
    )
    monkeypatch.setattr("agentflow_core.memory.sleep_time.set_full_context", lambda **_kwargs: None)
    monkeypatch.setattr("agentflow_core.memory.sleep_time.set_current_tenant", lambda *_args: None)


@pytest.mark.asyncio
async def test_containment_stops_event_and_queued_work_without_consuming_progress(monkeypatch):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    _last_creation_seq["conv-paused"] = 3
    schedule_memory_creation("conv-paused", "u1", "tenant-1")
    monkeypatch.setattr(sleep_time.settings, "AGENTFLOW_SLEEP_TIME_ENABLED", False)
    with patch("agentflow_core.memory.sleep_time.get_database", new_callable=AsyncMock) as get_db:
        await captured.pop()
        schedule_memory_creation("conv-paused", "u1", "tenant-1")
        assert captured == []
        get_db.assert_not_awaited()
    sleep_time.run_sleep_time_wiki_curation.assert_not_awaited()
    assert _last_creation_seq["conv-paused"] == 3

    # Resuming schedules only requested activity; the same pending slice remains.
    monkeypatch.setattr(sleep_time.settings, "AGENTFLOW_SLEEP_TIME_ENABLED", True)
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(2, start_seq=4)))
    memory = AsyncMock()
    monkeypatch.setattr(sleep_time, "review_memory", memory)
    with patch("agentflow_core.memory.sleep_time.get_database", new=AsyncMock(return_value=fake_db)):
        schedule_memory_creation("conv-paused", "u1", "tenant-1")
        assert len(captured) == 1
        await captured.pop()
    assert fake_db.get_conversation_parts.call_args_list[0].kwargs["min_seq"] == 3
    memory.assert_awaited_once()
    sleep_time.run_sleep_time_wiki_curation.assert_awaited_once()
    assert sleep_time.run_sleep_time_wiki_curation.await_args.kwargs["scope_partition_key"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_phase", ["preflight", "memory"])
async def test_missing_pricing_blocks_tenant_without_paid_wiki_or_continuation(monkeypatch, failure_phase):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)))
    monkeypatch.setattr(sleep_time, "MAX_MAINTENANCE_REVIEW_PARTS", 6)
    memory = AsyncMock()
    monkeypatch.setattr(sleep_time, "review_memory", memory)
    failing_call = sleep_time.validate_memory_embedding_pricing if failure_phase == "preflight" else memory
    failing_call.side_effect = sleep_time.ModelPricingMissingError("openai/text-embedding-3-small")

    with (
        patch("agentflow_core.memory.sleep_time.get_database", new=AsyncMock(return_value=fake_db)),
        patch.object(sleep_time.logger, "error") as log_error,
    ):
        schedule_memory_creation("conv-pricing", "u1", "tenant-1")
        await captured.pop()
        for _ in range(100):
            schedule_memory_creation("conv-pricing", "u1", "tenant-1")
        assert captured == []
        log_error.assert_called_once()
        assert log_error.call_args.kwargs["event"] == "sleep_time.pricing_blocked"
    if failure_phase == "preflight":
        memory.assert_not_awaited()
    sleep_time.run_sleep_time_wiki_curation.assert_not_awaited()
    assert "conv-pricing" not in _last_creation_seq
    assert not sleep_time.sleep_time_enabled("tenant-1")
    assert sleep_time.sleep_time_enabled("tenant-2")


@pytest.mark.asyncio
async def test_pause_allows_started_memory_to_settle_but_prevents_next_wiki_call(monkeypatch):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(2)))
    llm = SimpleNamespace(create_chat_completion=AsyncMock(return_value=_llm_response({"operations": []})))

    async def completed_provider_call(**_kwargs):
        monkeypatch.setattr(sleep_time.settings, "AGENTFLOW_SLEEP_TIME_ENABLED", False)
        # Represents a dispatched call returning after its accounting completed.
        return _llm_response({"operations": []})

    llm.create_chat_completion.side_effect = completed_provider_call
    _install_no_archival_candidates(monkeypatch)
    with (
        patch("agentflow_core.memory.sleep_time.get_database", new=AsyncMock(return_value=fake_db)),
        patch("agentflow_core.memory.sleep_time.list_core_memories", new=AsyncMock(return_value=[])),
        patch("agentflow_core.utils.service_registry.ServiceRegistry.get", return_value=llm),
    ):
        schedule_memory_creation("conv-in-flight", "u1", "tenant-1")
        await captured.pop()
    llm.create_chat_completion.assert_awaited_once()
    assert _last_creation_seq["conv-in-flight"] == 1
    sleep_time.run_sleep_time_wiki_curation.assert_not_awaited()


@pytest.mark.asyncio
async def test_sleep_time_rebinds_canonical_actor_through_internal_proxy(monkeypatch):
    from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot

    captured: list = []
    bound_context: dict = {}
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    actor = PrincipalRef(
        provider="auth0",
        issuer="https://issuer.example",
        subject="auth0|memory-user",
        kind="human",
    )
    scope_snapshot = RuntimeScopeSnapshot(
        runtime_provider="acme",
        runtime_scope_path=({"provider": "acme", "scopeType": "workspace", "scopeId": "w-1"},),
        runtime_effective_config={"workspace_id": "w-1"},
        runtime_context={"workspace": {"id": "w-1"}},
    )

    def _capture_context(**kwargs):
        bound_context.update(kwargs)

    monkeypatch.setattr("agentflow_core.memory.sleep_time.set_full_context", _capture_context)
    monkeypatch.setattr(
        "agentflow_core.memory.sleep_time.build_internal_proxy_principal",
        build_internal_proxy_principal,
    )

    async def _fake_get_db():
        return SimpleNamespace(get_conversation_parts=AsyncMock(return_value=[]))

    with patch("agentflow_core.memory.sleep_time.get_database", new=_fake_get_db):
        sleep_time.schedule_maintenance_recovery(
            "tenant-1",
            [
                PendingMaintenance(
                    conversation_id="conv-canonical",
                    user_id=actor.user_id,
                    agent_id=None,
                    runtime_scope_snapshot=scope_snapshot,
                )
            ],
        )
        await captured[0]

    principal = bound_context["auth_principal"]
    assert principal.user_id == actor.user_id
    assert principal.tenant_name == "tenant-1"
    assert principal.identity == actor
    assert principal.delegated_actor is not None
    assert principal.delegated_actor.identity == actor
    assert principal.credential_identity.provider == "agentflow"
    assert principal.token_use == "internal_proxy"
    assert principal.runtime_provider == "acme"
    assert principal.runtime_scope_path == scope_snapshot.runtime_scope_path
    assert principal.runtime_effective_config == scope_snapshot.runtime_effective_config
    assert principal.runtime_context == scope_snapshot.runtime_context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("explicit_snapshot", "token_use", "expected_reenrollment"),
    [
        pytest.param(False, None, True, id="fresh-request"),
        pytest.param(True, None, False, id="worker-recovery"),
        pytest.param(False, "internal_proxy", False, id="internal-proxy"),
    ],
)
async def test_sleep_time_reenrolls_legacy_progress_only_from_fresh_owner_activity(
    monkeypatch, explicit_snapshot, token_use, expected_reenrollment
):
    from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
    from agentflow_core.identity.principal import AuthenticatedPrincipal

    flags: list[bool] = []
    captured = []
    actor = PrincipalRef(provider="auth0", issuer="https://issuer.example", subject="auth0|scope-owner", kind="human")
    scope_path = ({"provider": "directory", "scopeType": "account", "scopeId": "account-a"},)
    principal = AuthenticatedPrincipal(
        identity=actor,
        tenant_name="tenant-1",
        runtime_provider="directory",
        runtime_scope_path=scope_path,
        runtime_effective_config={},
        runtime_context={},
        token_use=token_use,
    )
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured, reenrollment_flags=flags)
    monkeypatch.setattr(sleep_time.settings, "AGENTFLOW_SLEEP_TIME_ENABLED", True)
    monkeypatch.setattr("agentflow_core.memory.sleep_time.get_auth_principal", lambda: principal)
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=[]))
    if explicit_snapshot:
        sleep_time.schedule_maintenance_recovery(
            "tenant-1",
            [
                PendingMaintenance(
                    conversation_id="conv-legacy",
                    user_id=actor.user_id,
                    agent_id=None,
                    runtime_scope_snapshot=RuntimeScopeSnapshot.capture(principal),
                )
            ],
        )
    else:
        schedule_memory_creation("conv-legacy", actor.user_id, "tenant-1")
    with patch("agentflow_core.memory.sleep_time.get_database", new=AsyncMock(return_value=fake_db)):
        await captured.pop()

    assert flags == [expected_reenrollment, expected_reenrollment]


@pytest.mark.asyncio
async def test_create_user_only_path_applies_row_operations(monkeypatch):
    # This short transcript must still be collected; the 100k window is only a
    # maximum review size, never a minimum conversation length.
    captured = []
    partition_key = "scope:v1:sha256:" + "a" * 64
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured, scope_partition_key=partition_key)

    _last_creation_seq["conv-user"] = 3
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(2, start_seq=4)))

    async def _fake_get_db():
        return fake_db

    list_mock = AsyncMock(return_value=[])
    apply_mock = AsyncMock(return_value=[_memory(TEST_NEW_MEMORY_ID, "prefers concise replies")])
    llm_mock = AsyncMock(
        return_value=_llm_response(
            {
                "operations": [
                    {
                        "action": "add",
                        "memory_number": None,
                        "scope": "user",
                        "agent_id": None,
                        "kind": "core",
                        "content": "prefers concise replies",
                        "valid_until": None,
                        "set_valid_until": False,
                    }
                ]
            }
        )
    )

    with (
        patch("agentflow_core.memory.sleep_time.get_database", new=_fake_get_db),
        patch("agentflow_core.memory.sleep_time.list_core_memories", new=list_mock),
        _no_archival_candidates(),
        patch("agentflow_core.memory.sleep_time.apply_memory_operations", new=apply_mock),
        patch("agentflow_core.utils.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        schedule_memory_creation("conv-user", "u1", "tenant-1", agent_id=None)
        await captured[0]

    partition = MemoryScopePartition(partition_key)
    list_mock.assert_awaited_once_with("u1", scope="user", partition=partition)
    assert fake_db.get_conversation_parts.call_args_list[0].kwargs["min_seq"] == 3
    apply_mock.assert_awaited_once()
    user_id_arg, operations = apply_mock.await_args.args
    assert user_id_arg == "u1"
    assert apply_mock.await_args.kwargs["source_conversation_id"] == "conv-user"
    assert apply_mock.await_args.kwargs["maintenance_claim"].conversation_id == "conv-user"
    assert apply_mock.await_args.kwargs["maintenance_claim"].operation == "memory"
    assert apply_mock.await_args.kwargs["partition"] == partition
    assert [(op.action, op.scope, op.kind, op.content) for op in operations] == [
        ("add", "user", "core", "prefers concise replies")
    ]
    assert _last_creation_seq["conv-user"] == 5


def _single_add_llm() -> AsyncMock:
    return AsyncMock(
        return_value=_llm_response(
            {
                "operations": [
                    {
                        "action": "add",
                        "memory_number": None,
                        "scope": "user",
                        "agent_id": None,
                        "kind": "core",
                        "content": "prefers concise replies",
                        "valid_until": None,
                        "set_valid_until": False,
                    }
                ]
            }
        )
    )


async def _drive_user_consolidation(
    monkeypatch,
    apply_mock: AsyncMock,
    *,
    memory_enabled: list[bool] | None = None,
) -> None:
    captured: list = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    if memory_enabled is not None:
        _set_memory_learning(monkeypatch, *memory_enabled)
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)))

    async def _fake_get_db():
        return fake_db

    with (
        patch("agentflow_core.memory.sleep_time.get_database", new=_fake_get_db),
        patch("agentflow_core.memory.sleep_time.list_core_memories", new=AsyncMock(return_value=[])),
        _no_archival_candidates(),
        patch("agentflow_core.memory.sleep_time.apply_memory_operations", new=apply_mock),
        patch("agentflow_core.utils.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=_single_add_llm())
        schedule_memory_creation("conv-user", "u1", "tenant-1", agent_id=None)
        # The background task swallows any failure into the "error" outcome, so
        # awaiting it never raises — assert on the checkpoint side effect instead.
        await captured[0]


@pytest.mark.asyncio
async def test_transient_apply_failure_leaves_checkpoint_unchanged(monkeypatch):
    # A non-ValueError (embedder outage / DB blip) must leave the batch
    # unprocessed so the next turn retries it instead of dropping it.
    apply_mock = AsyncMock(side_effect=RuntimeError("embedder outage"))
    await _drive_user_consolidation(monkeypatch, apply_mock)

    apply_mock.assert_awaited_once()
    assert _last_creation_seq.get("conv-user", -1) == -1


@pytest.mark.asyncio
async def test_deterministic_apply_failure_leaves_checkpoint_unchanged(monkeypatch):
    # A ValueError is still an unsuccessful review. Preserve the batch so a
    # later run can retry it rather than silently losing its facts.
    apply_mock = AsyncMock(side_effect=ValueError("memory operation target not found: x"))
    await _drive_user_consolidation(monkeypatch, apply_mock)

    apply_mock.assert_awaited_once()
    assert _last_creation_seq.get("conv-user", -1) == -1


@pytest.mark.asyncio
async def test_disabling_memory_during_generation_prevents_write(monkeypatch):
    apply_mock = AsyncMock()
    await _drive_user_consolidation(monkeypatch, apply_mock, memory_enabled=[True, False])

    apply_mock.assert_not_awaited()
    assert _last_creation_seq.get("conv-user", -1) == -1


@pytest.mark.asyncio
async def test_operation_cap_failure_leaves_checkpoint_unchanged(monkeypatch):
    captured: list = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)))

    async def _fake_get_db():
        return fake_db

    operation = {
        "action": "add",
        "memory_number": None,
        "scope": "user",
        "agent_id": None,
        "kind": "core",
        "content": "durable fact",
        "valid_until": None,
        "set_valid_until": False,
    }
    apply_mock = AsyncMock()
    llm_mock = AsyncMock(return_value=_llm_response({"operations": [operation] * (MAX_MEMORY_OPERATIONS + 1)}))
    with (
        patch("agentflow_core.memory.sleep_time.get_database", new=_fake_get_db),
        patch("agentflow_core.memory.sleep_time.list_core_memories", new=AsyncMock(return_value=[])),
        _no_archival_candidates(),
        patch("agentflow_core.memory.sleep_time.apply_memory_operations", new=apply_mock),
        patch("agentflow_core.utils.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        schedule_memory_creation("conv-user", "u1", "tenant-1", agent_id=None)
        await captured[0]

    apply_mock.assert_not_awaited()
    assert _last_creation_seq.get("conv-user", -1) == -1


@pytest.mark.asyncio
async def test_create_agent_path_fetches_user_and_agent_memories(monkeypatch):
    monkeypatch.setattr("agentflow_core.memory.sleep_time.AgentDefinitionStore", lambda db: db)
    from agentflow_core.observability.usage_context import get_agent_id, get_agent_name, set_agent_id, set_agent_name

    captured = []
    observed_attribution: list[tuple[str, str | None, str | None]] = []
    metrics: list[tuple[str, list[str]]] = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    monkeypatch.setattr(
        sleep_time,
        "safe_increment",
        lambda metric, *, tags: metrics.append((metric, tags)),
    )

    fake_db = SimpleNamespace(
        get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)),
        get_agent=AsyncMock(return_value=SimpleNamespace(name="EmailsAgent")),
    )

    async def _fake_get_db():
        return fake_db

    list_mock = AsyncMock(
        side_effect=[
            [_memory(TEST_MEMORY_ID)],
            [_memory(TEST_AGENT_MEMORY_ID, scope="agent", agent_id="agent-emails")],
        ]
    )

    async def _apply(*_args, **_kwargs):
        observed_attribution.append(("apply", get_agent_name(), get_agent_id()))
        return [_memory(TEST_NEW_MEMORY_ID, scope="agent", agent_id="agent-emails")]

    apply_mock = AsyncMock(side_effect=_apply)

    async def _llm(**kwargs):
        observed_attribution.append(("review", get_agent_name(), get_agent_id()))
        payload = {
            "operations": [
                _review_operation("delete"),
                _review_operation(
                    "update",
                    memory_number=2,
                    scope="agent",
                    agent_id="agent-emails",
                    content="Use the weekly digest template.",
                ),
            ]
        }
        validate_strict_json_schema_response_format(kwargs["response_format"])
        validate_json_schema_response(json.dumps(payload), kwargs["response_format"])
        return _llm_response(payload)

    llm_mock = AsyncMock(side_effect=_llm)

    async def _candidates(*_args, **_kwargs):
        observed_attribution.append(("candidates", get_agent_name(), get_agent_id()))
        return [], []

    candidates_mock = AsyncMock(side_effect=_candidates)
    with (
        patch("agentflow_core.memory.sleep_time.get_database", new=_fake_get_db),
        patch("agentflow_core.memory.sleep_time.list_core_memories", new=list_mock),
        _no_archival_candidates(on_embed=candidates_mock) as select_candidates,
        patch("agentflow_core.memory.sleep_time.apply_memory_operations", new=apply_mock),
        patch("agentflow_core.utils.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        set_agent_id("leaked-id")
        set_agent_name("LeakedAgent")
        schedule_memory_creation("conv-agent", "u1", "tenant-1", agent_id="agent-emails")
        await captured[0]

    assert list_mock.await_args_list[0].args == ("u1",)

    partition = MemoryScopePartition(None)
    assert list_mock.await_args_list[0].kwargs == {"scope": "user", "partition": partition}
    assert list_mock.await_args_list[1].args == ("u1",)
    assert list_mock.await_args_list[1].kwargs == {
        "scope": "agent",
        "agent_id": "agent-emails",
        "partition": partition,
    }
    candidates_mock.assert_awaited_once()
    assert [(call.kwargs["scope"], call.kwargs.get("agent_id")) for call in select_candidates.await_args_list] == [
        ("user", None),
        ("agent", "agent-emails"),
    ]
    _, operations = apply_mock.await_args.args
    assert apply_mock.await_args.kwargs["partition"] == partition
    assert [(op.action, op.id, op.scope, op.agent_id, op.kind) for op in operations] == [
        ("delete", TEST_MEMORY_ID, "user", None, None),
        ("update", TEST_AGENT_MEMORY_ID, "agent", "agent-emails", None),
    ]
    assert observed_attribution == [
        ("candidates", None, "agent-emails"),
        ("review", None, "agent-emails"),
        ("apply", None, "agent-emails"),
    ]
    assert metrics.count(("sleep_time_provider_dispatch", ["operation:memory", "tenant:tenant-1"])) == 1
    assert (get_agent_name(), get_agent_id()) == ("LeakedAgent", "leaked-id")


@pytest.mark.asyncio
async def test_user_scope_memory_creation_attributes_to_main_agent(monkeypatch):
    """The user-scope memory creation runs after ``_create`` cleared the agent
    contextvars, so its memory LLM call would record agent_id/agent_name NULL
    ("Unattributed") without explicit attribution. It is MainAgent's user-scope
    work, so the call must run under the MainAgent attribution binding (name =
    MAIN_AGENT_NAME, id cleared so a name-only row merges via the rollup)."""
    from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
    from agentflow_core.observability.usage_context import get_agent_id, get_agent_name, set_agent_id, set_agent_name

    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)

    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)))

    async def _fake_get_db():
        return fake_db

    observed: dict[str, object] = {}

    async def _llm(**kwargs):  # noqa: ARG001
        # Capture attribution exactly as the usage recorder reads it at call time.
        observed["agent_name"] = get_agent_name()
        observed["agent_id"] = get_agent_id()
        observed["context_agent_id"] = getattr(kwargs.get("context"), "agent_id", "MISSING")
        return _llm_response({"operations": []})

    async def _candidates(*_args, **_kwargs):
        observed["embedding_agent_name"] = get_agent_name()
        observed["embedding_agent_id"] = get_agent_id()
        return [], []

    list_mock = AsyncMock(return_value=[])

    with (
        patch("agentflow_core.memory.sleep_time.get_database", new=_fake_get_db),
        patch("agentflow_core.memory.sleep_time.list_core_memories", new=list_mock),
        _no_archival_candidates(on_embed=_candidates),
        patch("agentflow_core.utils.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=_llm)
        # A stale binding from prior work must not survive into the memory row.
        set_agent_id("leaked-id")
        set_agent_name("LeakedAgent")
        schedule_memory_creation("conv-user-attr", "u1", "tenant-1", agent_id=None)
        await captured[0]

    assert observed["agent_name"] == MAIN_AGENT_NAME
    assert observed["agent_id"] is None
    # The user-scope call carries no agent id on its context (resolution is via
    # the MainAgent name binding, not a context id).
    assert observed["context_agent_id"] is None
    assert observed["embedding_agent_name"] == MAIN_AGENT_NAME
    assert observed["embedding_agent_id"] is None
    # The pre-existing binding is restored after the off-turn block exits.
    assert get_agent_name() == "LeakedAgent"
    assert get_agent_id() == "leaked-id"


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain_ack", [False, True])
async def test_remote_suppression_is_consumed_once_across_workers(monkeypatch, uncertain_ack):
    shared = {}

    async def set_remote(key, value, **_kwargs):
        shared[key] = value
        if uncertain_ack:
            raise sleep_time.redis.exceptions.ConnectionError("SET committed but acknowledgement was lost")

    async def consume_remote(key):
        return shared.pop(key, None)

    redis = SimpleNamespace(set=set_remote, getdel=consume_remote)
    monkeypatch.setattr(sleep_time, "get_shared_redis", AsyncMock(return_value=redis))
    writer_state = OrderedDict()
    monkeypatch.setattr(sleep_time._local, "suppressed_conversations", writer_state)
    await sleep_time.suppress_memory_creation("tenant-a", "shared-conversation")

    monkeypatch.setattr(sleep_time._local, "suppressed_conversations", OrderedDict())
    assert await sleep_time.consume_memory_suppression("tenant-b", "shared-conversation") is False
    assert await sleep_time.consume_memory_suppression("tenant-a", "shared-conversation") is True
    monkeypatch.setattr(sleep_time._local, "suppressed_conversations", writer_state)
    assert await sleep_time.consume_memory_suppression("tenant-a", "shared-conversation") is False


@pytest.mark.asyncio
async def test_local_suppression_cannot_survive_redis_recovery_and_a_later_outage(monkeypatch):
    monkeypatch.setattr(sleep_time._local, "suppressed_conversations", OrderedDict())
    get_redis = AsyncMock(return_value=None)
    monkeypatch.setattr(sleep_time, "get_shared_redis", get_redis)
    await sleep_time.suppress_memory_creation("tenant-a", "shared-conversation")
    assert await sleep_time.consume_memory_suppression("tenant-b", "shared-conversation") is False

    # After recovery Redis is authoritative, even when it has no suppression for this conversation.
    get_redis.return_value = SimpleNamespace(getdel=AsyncMock(return_value=None))
    assert await sleep_time.consume_memory_suppression("tenant-a", "shared-conversation") is False
    get_redis.return_value = None
    assert await sleep_time.consume_memory_suppression("tenant-a", "shared-conversation") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("difference", ["same", "cursor", "partition"])
async def test_explicit_memory_suppression_still_invokes_wiki_curation(monkeypatch, difference):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    wiki_mock = AsyncMock()
    monkeypatch.setattr(sleep_time, "run_sleep_time_wiki_curation", wiki_mock)
    await sleep_time.suppress_memory_creation("tenant-1", "conv-suppressed-wiki")
    original_claim = sleep_time.claim_maintenance
    wiki_partition = "scope:v1:sha256:" + "b" * 64 if difference == "partition" else None

    async def claim_with_independent_bounds(*args, **kwargs):
        from dataclasses import replace

        claim = await original_claim(*args, **kwargs)
        if claim.operation == "wiki":
            return replace(claim, after_seq=2 if difference == "cursor" else -1, scope_partition_key=wiki_partition)
        return claim

    async def get_parts(*_args, min_seq=None, **_kwargs):
        return [part for part in _conversation_parts(6) if min_seq is None or part.seq > min_seq]

    monkeypatch.setattr(sleep_time, "claim_maintenance", claim_with_independent_bounds)
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(side_effect=get_parts))

    async def _fake_get_db():
        return fake_db

    with patch("agentflow_core.memory.sleep_time.get_database", new=_fake_get_db):
        schedule_memory_creation("conv-suppressed-wiki", "u1", "tenant-1", agent_id=None)
        await captured[0]

    wiki_mock.assert_awaited_once()
    assert wiki_mock.await_args.kwargs["scope_partition_key"] == wiki_partition
    assert ("msg 0" in wiki_mock.await_args.kwargs["conversation_text"]) is (difference != "cursor")
    assert _last_creation_seq["conv-suppressed-wiki"] == 5
    assert not await sleep_time.consume_memory_suppression("tenant-1", "conv-suppressed-wiki")
    # Only identical owner/visibility/cursor bounds share a load; distinct claims keep independent inputs.
    assert fake_db.get_conversation_parts.await_count == (1 if difference == "same" else 2)


@pytest.mark.asyncio
async def test_disabled_memory_skips_creation_but_still_invokes_wiki_curation(monkeypatch):
    from uuid import uuid4

    from agentflow_core.maintenance_progress import MaintenanceClaim

    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    partition = "scope:v1:sha256:" + "a" * 64

    async def claim_with_scope(conversation, user, operation, *, allow_fresh_owner_activity=False):
        assert isinstance(allow_fresh_owner_activity, bool)
        return MaintenanceClaim(
            conversation_id=conversation,
            operation=operation,
            token=uuid4(),
            after_seq=-1,
            through_seq=999999,
            user_id=user,
            scope_partition_key=partition,
        )

    monkeypatch.setattr(sleep_time, "claim_maintenance", claim_with_scope)
    memory_mock = AsyncMock()
    wiki_mock = AsyncMock(side_effect=RuntimeError("wiki unavailable"))
    _set_memory_learning(monkeypatch, False)
    monkeypatch.setattr(sleep_time, "review_memory", memory_mock)
    monkeypatch.setattr(sleep_time, "run_sleep_time_wiki_curation", wiki_mock)

    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)))

    async def _fake_get_db():
        return fake_db

    with patch("agentflow_core.memory.sleep_time.get_database", new=_fake_get_db):
        schedule_memory_creation("conv-disabled", "u1", "tenant-1", agent_id=None)
        await captured[0]

    memory_mock.assert_not_awaited()
    wiki_mock.assert_awaited_once()
    assert wiki_mock.await_args.kwargs["scope_partition_key"] == partition
    assert "conv-disabled" not in _last_creation_seq


@pytest.mark.asyncio
async def test_schedule_memory_creation_reports_error_for_any_exception(monkeypatch):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    metrics: list[tuple[str, list[str]]] = []

    class ProviderLayerError(Exception):
        pass

    async def _fake_get_db():
        raise ProviderLayerError("provider tier unavailable")

    def _safe_increment(metric_name: str, *, tags: list[str]) -> None:
        metrics.append((metric_name, tags))

    monkeypatch.setattr(sleep_time, "safe_increment", _safe_increment)

    with patch("agentflow_core.memory.sleep_time.get_database", new=_fake_get_db):
        schedule_memory_creation("conv-error", "u1", "tenant-1", agent_id=None)
        await captured[0]

    assert ("sleep_time_memory", ["outcome:error", "tenant:tenant-1"]) in metrics
    assert ("sleep_time_wiki_curation", ["outcome:wiki_error", "tenant:tenant-1"]) in metrics


@pytest.mark.asyncio
async def test_memory_failure_still_runs_wiki_with_separate_outcomes(monkeypatch):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)))
    memory_mock = AsyncMock(side_effect=RuntimeError("memory store unavailable"))
    metrics: list[tuple[str, list[str]]] = []

    async def _fake_get_db():
        return fake_db

    async def _wiki_success(**kwargs):
        kwargs["outcome"]("wiki_updated")

    def _safe_increment(metric_name: str, *, tags: list[str]) -> None:
        metrics.append((metric_name, tags))

    monkeypatch.setattr(sleep_time, "review_memory", memory_mock)
    monkeypatch.setattr(sleep_time, "run_sleep_time_wiki_curation", _wiki_success)
    monkeypatch.setattr(sleep_time, "safe_increment", _safe_increment)

    with patch("agentflow_core.memory.sleep_time.get_database", new=_fake_get_db):
        schedule_memory_creation("conv-memory-failure", "u1", "tenant-1", agent_id=None)
        await captured[0]

    memory_mock.assert_awaited_once()
    assert ("sleep_time_memory", ["outcome:error", "tenant:tenant-1"]) in metrics
    assert ("sleep_time_wiki_curation", ["outcome:wiki_updated", "tenant:tenant-1"]) in metrics


@pytest.mark.asyncio
async def test_wiki_failure_does_not_change_successful_memory_outcome(monkeypatch):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)))
    memory_finished = False
    metrics: list[tuple[str, list[str]]] = []

    async def _fake_get_db():
        return fake_db

    async def _memory_success(**kwargs):
        nonlocal memory_finished
        memory_finished = True
        kwargs["outcome"]("updated", operations=1, rows=1)

    async def _wiki_failure(**_kwargs):
        assert memory_finished is True
        raise RuntimeError("wiki store unavailable")

    def _safe_increment(metric_name: str, *, tags: list[str]) -> None:
        metrics.append((metric_name, tags))

    monkeypatch.setattr(sleep_time, "review_memory", _memory_success)
    monkeypatch.setattr(sleep_time, "run_sleep_time_wiki_curation", _wiki_failure)
    monkeypatch.setattr(sleep_time, "safe_increment", _safe_increment)

    with patch("agentflow_core.memory.sleep_time.get_database", new=_fake_get_db):
        schedule_memory_creation("conv-wiki-failure", "u1", "tenant-1", agent_id=None)
        await captured[0]

    assert memory_finished is True
    assert ("sleep_time_memory", ["outcome:updated", "tenant:tenant-1"]) in metrics
    assert ("sleep_time_wiki_curation", ["outcome:wiki_error", "tenant:tenant-1"]) in metrics
    assert not any(metric_name == "sleep_time_memory" and "outcome:error" in tags for metric_name, tags in metrics)


@pytest.mark.asyncio
async def test_memory_preparation_failure_does_not_block_wiki(monkeypatch):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)))
    memory_mock = AsyncMock()
    metrics: list[tuple[str, list[str]]] = []

    async def _fake_get_db():
        return fake_db

    async def _wiki_success(**kwargs):
        kwargs["outcome"]("wiki_unchanged")

    def _safe_increment(metric_name: str, *, tags: list[str]) -> None:
        metrics.append((metric_name, tags))

    monkeypatch.setattr(
        sleep_time,
        "consume_memory_suppression",
        AsyncMock(side_effect=RuntimeError("suppression store unavailable")),
    )
    monkeypatch.setattr(sleep_time, "review_memory", memory_mock)
    monkeypatch.setattr(sleep_time, "run_sleep_time_wiki_curation", _wiki_success)
    monkeypatch.setattr(sleep_time, "safe_increment", _safe_increment)

    with patch("agentflow_core.memory.sleep_time.get_database", new=_fake_get_db):
        schedule_memory_creation("conv-memory-preparation-failure", "u1", "tenant-1", agent_id=None)
        await captured[0]

    memory_mock.assert_not_awaited()
    assert ("sleep_time_memory", ["outcome:error", "tenant:tenant-1"]) in metrics
    assert ("sleep_time_wiki_curation", ["outcome:wiki_unchanged", "tenant:tenant-1"]) in metrics


@pytest.mark.asyncio
async def test_memory_preparation_failure_is_not_masked_by_min_parts_gate(monkeypatch):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    conversation_id = "conv-memory-preparation-below-threshold"
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(2, start_seq=7)))
    metrics: list[tuple[str, list[str]]] = []
    wiki_mock = AsyncMock()

    async def _fake_get_db():
        return fake_db

    def _safe_increment(metric_name: str, *, tags: list[str]) -> None:
        metrics.append((metric_name, tags))

    _last_creation_seq[conversation_id] = 6
    monkeypatch.setattr(
        sleep_time,
        "consume_memory_suppression",
        AsyncMock(side_effect=RuntimeError("suppression store unavailable")),
    )
    monkeypatch.setattr(sleep_time, "run_sleep_time_wiki_curation", wiki_mock)
    monkeypatch.setattr(sleep_time, "safe_increment", _safe_increment)

    with patch("agentflow_core.memory.sleep_time.get_database", new=_fake_get_db):
        schedule_memory_creation(conversation_id, "u1", "tenant-1", agent_id=None)
        await captured[0]

    assert ("sleep_time_memory", ["outcome:error", "tenant:tenant-1"]) in metrics
    assert ("sleep_time_memory", ["outcome:skipped_min_parts", "tenant:tenant-1"]) not in metrics
    wiki_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_memory_cancellation_propagates_without_starting_wiki(monkeypatch):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)))
    memory_mock = AsyncMock(side_effect=asyncio.CancelledError())
    wiki_mock = AsyncMock()

    async def _fake_get_db():
        return fake_db

    monkeypatch.setattr(sleep_time, "review_memory", memory_mock)
    monkeypatch.setattr(sleep_time, "run_sleep_time_wiki_curation", wiki_mock)

    with patch("agentflow_core.memory.sleep_time.get_database", new=_fake_get_db):
        schedule_memory_creation("conv-memory-cancelled", "u1", "tenant-1", agent_id=None)
        with pytest.raises(asyncio.CancelledError):
            await captured[0]

    memory_mock.assert_awaited_once()
    wiki_mock.assert_not_awaited()


def test_streaming_content_is_not_checkpointed_or_skipped_over():
    streaming = _part("agent_text", "still composing", seq=1)
    streaming.status = "streaming"
    parts = [_part("user", "a decision", seq=0), streaming, _part("user", "later content", seq=2)]
    reviewed, cursor = sleep_time._select_review_parts(parts)
    assert reviewed == parts[:1]
    assert cursor == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("field, value", [("action", []), ("scope", {}), ("kind", {})])
async def test_malformed_enum_reports_rejected_review_without_writes(monkeypatch, field, value):
    operation = _review_operation("update", content="Corrected fact.")
    operation[field] = value
    apply_mock, _schema, outcomes = await _review_llm_operations(monkeypatch, [operation], [_memory()])
    apply_mock.assert_not_awaited()
    assert outcomes == ["skipped_malformed"]
