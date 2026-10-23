import asyncio
from datetime import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import build_internal_proxy_principal
from framework.database.base import MemoryData
from framework.identity.principal import PrincipalRef
from framework.memory import sleep_time
from framework.memory.memory_service import MAX_MEMORY_OPERATIONS, MemoryOperation
from framework.memory.sleep_time import (
    _MAX_TRACKED_CONVERSATIONS,
    _MEMORY_OPERATION_SCHEMA,
    _consume_memory_suppression,
    _format_current_memories,
    _format_parts,
    _lru_touch,
    _parse_memory_operations,
    _resolve_agent_label,
    _schedule_counter,
    _scope_tag,
    _suppressed_conversations,
    schedule_memory_creation,
)

pytestmark = [pytest.mark.unit]

# Persistence is a real ownership boundary; PostgreSQL semantics are tested in integration.
_last_creation_seq = {}

TEST_MEMORY_ID = "00000000-0000-4000-8000-000000000001"
TEST_AGENT_MEMORY_ID = "00000000-0000-4000-8000-000000000002"
TEST_NEW_MEMORY_ID = "00000000-0000-4000-8000-000000000003"


def _part(part_type: str, content: str | None = None, *, seq: int | None = None):
    part = SimpleNamespace(part_type=part_type, content=content)
    if seq is not None:
        part.seq = seq
    return part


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
        created_at="2026-01-01T00:00:00",
        updated_at="2026-01-01T00:00:00",
    )


def _llm_response(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])


def _conversation_parts(n: int = 6, *, start_seq: int = 0) -> list[SimpleNamespace]:
    return [_part("user" if i % 2 == 0 else "agent", f"msg {i}", seq=start_seq + i) for i in range(n)]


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
    monkeypatch.setattr(sleep_time, "_count_transcript_tokens", lambda text: max(1, len(text) // 4))
    long_message = ("background " * 80) + "DECISION: launch the Zeta pilot on 2026-07-20."

    result = _format_parts([_part("user", long_message), _part("agent_text", "Confirmed.")])

    assert "DECISION: launch the Zeta pilot on 2026-07-20." in result
    assert len(long_message) > 500


def test_format_parts_uses_token_budget_and_keeps_oversized_message_tail(monkeypatch):
    monkeypatch.setattr(sleep_time, "SLEEP_TIME_TRANSCRIPT_TOKEN_BUDGET", 80)
    monkeypatch.setattr(sleep_time, "_count_transcript_tokens", lambda text: len(text))
    long_message = "context-" * 40 + "DECISION-END"

    result = _format_parts([_part("user", long_message)])

    assert sleep_time._TRANSCRIPT_OMISSION_MARKER.strip() in result
    assert result.endswith("DECISION-END")
    assert len(result) <= 80


def test_format_parts_keeps_a_shorter_than_100k_transcript_intact(monkeypatch):
    monkeypatch.setattr(sleep_time, "_count_transcript_tokens", lambda text: len(text))
    content = "x" * 20_000

    result = _format_parts([_part("user", content)])

    assert result == f"user: {content}"


def test_select_review_parts_keeps_the_oldest_bounded_prefix(monkeypatch):
    monkeypatch.setattr(sleep_time, "SLEEP_TIME_TRANSCRIPT_TOKEN_BUDGET", 70)
    monkeypatch.setattr(sleep_time, "_count_transcript_tokens", lambda text: len(text))
    parts = [
        _part("user", "a" * 20, seq=7),
        _part("agent", "b" * 20, seq=8),
        _part("user", "c" * 20, seq=9),
        _part("agent", "d" * 20, seq=10),
    ]

    selected, processed_seq = sleep_time._select_review_parts(parts)

    assert [part.seq for part in selected] == [7, 8]
    assert processed_seq == 8
    assert "a" * 20 in sleep_time._format_parts(selected)
    assert "d" * 20 not in sleep_time._format_parts(selected)


def test_select_review_parts_does_not_checkpoint_part_after_exhausted_budget(monkeypatch):
    monkeypatch.setattr(sleep_time, "SLEEP_TIME_TRANSCRIPT_TOKEN_BUDGET", 26)
    monkeypatch.setattr(sleep_time, "_count_transcript_tokens", lambda text: len(text))
    parts = [_part("user", "a" * 20, seq=7), _part("agent", "b", seq=8)]

    selected, processed_seq = sleep_time._select_review_parts(parts)

    assert [part.seq for part in selected] == [7]
    assert processed_seq == 7


def test_select_review_parts_checkpoints_an_oversized_first_part(monkeypatch):
    monkeypatch.setattr(sleep_time, "SLEEP_TIME_TRANSCRIPT_TOKEN_BUDGET", 80)
    monkeypatch.setattr(sleep_time, "_count_transcript_tokens", lambda text: len(text))
    long_message = "context-" * 40 + "DECISION-END"
    parts = [_part("user", long_message, seq=7), _part("agent", "after", seq=8)]

    selected, processed_seq = sleep_time._select_review_parts(parts)

    assert [part.seq for part in selected] == [7]
    assert processed_seq == 7
    rendered = sleep_time._format_parts(selected)
    assert sleep_time._TRANSCRIPT_OMISSION_MARKER.strip() in rendered
    assert rendered.endswith("DECISION-END")


@pytest.mark.asyncio
async def test_select_archival_candidates_bounds_embedding_query(monkeypatch):
    monkeypatch.setattr(sleep_time, "ARCHIVAL_QUERY_TOKEN_BUDGET", 100)
    monkeypatch.setattr(sleep_time, "_count_transcript_tokens", lambda text: len(text))
    embed_mock = AsyncMock(return_value=[0.1, 0.2])
    select_mock = AsyncMock(return_value=[])
    monkeypatch.setattr("framework.memory.embedding.embed_memory_query", embed_mock)
    monkeypatch.setattr("framework.memory.memory_service.select_archival_candidates", select_mock)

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
    monkeypatch.setattr("framework.llm.litellm_service._litellm_token_counter", lambda **_kwargs: 0)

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
async def test_resolve_agent_label_returns_name_from_db():
    db = SimpleNamespace(get_agent=AsyncMock(return_value=SimpleNamespace(name="EmailsAgent")))
    label = await _resolve_agent_label(db, "agent-123")
    assert label == "EmailsAgent"
    db.get_agent.assert_awaited_once_with("agent-123")


@pytest.mark.asyncio
async def test_resolve_agent_label_falls_back_when_missing():
    db = SimpleNamespace(get_agent=AsyncMock(return_value=None))
    assert await _resolve_agent_label(db, "agent-missing") == "agent-missing"


def test_operation_schema_requires_operations_array():
    schema = _MEMORY_OPERATION_SCHEMA["json_schema"]["schema"]
    assert set(schema["properties"].keys()) == {"operations"}
    assert schema["required"] == ["operations"]
    item = schema["properties"]["operations"]["items"]
    assert item["properties"]["action"]["enum"] == ["add", "update", "delete"]
    assert "valid_until" in item["required"]
    assert item["additionalProperties"] is False
    assert schema["properties"]["operations"]["maxItems"] == MAX_MEMORY_OPERATIONS


def test_parse_memory_operations_rejects_output_above_safe_cap():
    operation = {
        "action": "add",
        "id": None,
        "scope": "user",
        "agent_id": None,
        "kind": "core",
        "content": "durable fact",
    }

    with pytest.raises(ValueError, match="operations cannot exceed 20 items"):
        _parse_memory_operations(
            {"operations": [operation] * (MAX_MEMORY_OPERATIONS + 1)},
            active_agent_id=None,
        )


def test_format_current_memories_includes_row_identity():
    rendered = _format_current_memories([_memory(TEST_MEMORY_ID, "prefers concise replies")])
    assert f"id={TEST_MEMORY_ID}" in rendered
    assert "scope=user" in rendered
    assert "kind=core" in rendered
    assert '"prefers concise replies"' in rendered


def test_parse_memory_operations_validates_agent_scope():
    payload = {
        "operations": [
            {
                "action": "add",
                "id": None,
                "scope": "agent",
                "agent_id": "agent-x",
                "kind": "core",
                "content": "Use shorter replies in this agent.",
                "valid_until": None,
            }
        ]
    }
    operations = _parse_memory_operations(payload, active_agent_id="agent-x")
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
        _parse_memory_operations(payload, active_agent_id="agent-y")


def test_parse_memory_operations_requires_valid_until_field():
    payload = {
        "operations": [
            {
                "action": "add",
                "id": None,
                "scope": "user",
                "agent_id": None,
                "kind": "archival",
                "content": "The launch is temporary.",
            }
        ]
    }

    with pytest.raises(ValueError, match="valid_until is required"):
        _parse_memory_operations(payload, active_agent_id=None)


def test_parse_memory_operations_converts_aware_valid_until_to_utc():
    payload = {
        "operations": [
            {
                "action": "add",
                "id": None,
                "scope": "user",
                "agent_id": None,
                "kind": "archival",
                "content": "The launch is temporary.",
                "valid_until": "2026-08-01T12:00:00-04:00",
            }
        ]
    }

    operations = _parse_memory_operations(payload, active_agent_id=None)

    assert operations[0].valid_until == datetime(2026, 8, 1, 16)


def test_format_current_memories_emits_parseable_utc_valid_until():
    rendered = _format_current_memories([_memory(kind="archival", valid_until=datetime(2026, 8, 1, 12))])
    serialized_valid_until = rendered.split("valid_until=", 1)[1].split(";", 1)[0]
    valid_until = json.loads(serialized_valid_until)

    assert valid_until == "2026-08-01T12:00:00+00:00"
    operations = _parse_memory_operations(
        {
            "operations": [
                {
                    "action": "update",
                    "id": TEST_MEMORY_ID,
                    "scope": "user",
                    "agent_id": None,
                    "kind": None,
                    "content": "The launch is temporary.",
                    "valid_until": valid_until,
                }
            ]
        },
        active_agent_id=None,
    )

    assert operations[0].valid_until == datetime(2026, 8, 1, 12)


def test_parse_memory_operations_rejects_naive_valid_until():
    payload = {
        "operations": [
            {
                "action": "add",
                "id": None,
                "scope": "user",
                "agent_id": None,
                "kind": "archival",
                "content": "The launch is temporary.",
                "valid_until": "2026-08-01T12:00:00",
            }
        ]
    }

    with pytest.raises(ValueError, match="must include a timezone"):
        _parse_memory_operations(payload, active_agent_id=None)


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
        "id": TEST_MEMORY_ID,
        "scope": "user",
        "valid_until": None,
    }
    operation[field] = value

    with pytest.raises(ValueError, match=match):
        _parse_memory_operations({"operations": [operation]}, active_agent_id=None)


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    # Most tests exercise the maintenance workflow itself. Opt them in
    # explicitly so the production default remains fail-closed.
    monkeypatch.setattr(sleep_time.settings, "AGENTFLOW_SLEEP_TIME_ENABLED", True)
    _schedule_counter.clear()
    _last_creation_seq.clear()
    _suppressed_conversations.clear()
    sleep_time._pricing_blocked_tenants.clear()
    yield
    _schedule_counter.clear()
    _last_creation_seq.clear()
    _suppressed_conversations.clear()
    sleep_time._pricing_blocked_tenants.clear()


def _patch_sleep_time_runtime(monkeypatch, *, captured_coros: list, scope_partition_key: str | None = None) -> None:
    def _capture(coro, *, description, on_error=None):  # noqa: ARG001
        captured_coros.append(coro)
        return None

    async def _no_sleep(_seconds):
        return None

    from uuid import uuid4

    from framework.memory.maintenance_progress import MaintenanceClaim

    wiki_progress = {}

    async def claim(conversation, _user, operation):
        progress = _last_creation_seq if operation == "memory" else wiki_progress
        return MaintenanceClaim(
            conversation,
            operation,
            uuid4(),
            0,
            progress.get(conversation, -1),
            999999,
            _user,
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
    monkeypatch.setattr(sleep_time, "_get_redis", AsyncMock(return_value=None))
    monkeypatch.setattr(sleep_time, "_memory_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(sleep_time, "get_tenant_id", lambda: "tenant-1")
    monkeypatch.setattr(sleep_time, "_run_wiki_curation", AsyncMock())
    monkeypatch.setattr(sleep_time, "validate_memory_embedding_pricing", AsyncMock())
    monkeypatch.setattr(
        "framework.context.tool_context.build_internal_proxy_principal",
        lambda **_kwargs: object(),
    )
    monkeypatch.setattr("framework.context.tool_context.set_full_context", lambda **_kwargs: None)
    monkeypatch.setattr("framework.database.connection.set_current_tenant", lambda *_args: None)


@pytest.mark.asyncio
async def test_containment_stops_event_and_queued_work_without_consuming_progress(monkeypatch):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    _last_creation_seq["conv-paused"] = 3
    schedule_memory_creation("conv-paused", "u1", "tenant-1")
    monkeypatch.setattr(sleep_time.settings, "AGENTFLOW_SLEEP_TIME_ENABLED", False)
    with patch("framework.database.connection.get_database", new_callable=AsyncMock) as get_db:
        await captured.pop()
        schedule_memory_creation("conv-paused", "u1", "tenant-1")
        assert captured == []
        get_db.assert_not_awaited()
    sleep_time._run_wiki_curation.assert_not_awaited()
    assert _last_creation_seq["conv-paused"] == 3

    # Resuming schedules only requested activity; the same pending slice remains.
    monkeypatch.setattr(sleep_time.settings, "AGENTFLOW_SLEEP_TIME_ENABLED", True)
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(2, start_seq=4)))
    memory = AsyncMock()
    monkeypatch.setattr(sleep_time, "_create_user_only", memory)
    with patch("framework.database.connection.get_database", new=AsyncMock(return_value=fake_db)):
        schedule_memory_creation("conv-paused", "u1", "tenant-1")
        assert len(captured) == 1
        await captured.pop()
    assert fake_db.get_conversation_parts.call_args_list[0].kwargs["min_seq"] == 3
    memory.assert_awaited_once()
    sleep_time._run_wiki_curation.assert_awaited_once()
    assert sleep_time._run_wiki_curation.await_args.kwargs["scope_partition_key"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_phase", ["preflight", "memory"])
async def test_missing_pricing_blocks_tenant_without_paid_wiki_or_continuation(monkeypatch, failure_phase):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)))
    monkeypatch.setattr(sleep_time, "SLEEP_TIME_PART_FETCH_LIMIT", 6)
    memory = AsyncMock()
    monkeypatch.setattr(sleep_time, "_create_user_only", memory)
    failing_call = sleep_time.validate_memory_embedding_pricing if failure_phase == "preflight" else memory
    failing_call.side_effect = sleep_time.ModelPricingMissingError("openai/text-embedding-3-small")

    with (
        patch("framework.database.connection.get_database", new=AsyncMock(return_value=fake_db)),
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
    sleep_time._run_wiki_curation.assert_not_awaited()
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
    monkeypatch.setattr(sleep_time, "_select_archival_candidates", AsyncMock(return_value=([], [])))
    with (
        patch("framework.database.connection.get_database", new=AsyncMock(return_value=fake_db)),
        patch("framework.memory.memory_service.list_core_memories", new=AsyncMock(return_value=[])),
        patch("framework.services.service_registry.ServiceRegistry.get", return_value=llm),
    ):
        schedule_memory_creation("conv-in-flight", "u1", "tenant-1")
        await captured.pop()
    llm.create_chat_completion.assert_awaited_once()
    assert _last_creation_seq["conv-in-flight"] == 1
    sleep_time._run_wiki_curation.assert_not_awaited()


@pytest.mark.asyncio
async def test_sleep_time_rebinds_canonical_actor_through_internal_proxy(monkeypatch):
    captured: list = []
    bound_context: dict = {}
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    actor = PrincipalRef(
        provider="auth0",
        issuer="https://issuer.example",
        subject="auth0|memory-user",
        kind="human",
    )

    def _capture_context(**kwargs):
        bound_context.update(kwargs)

    monkeypatch.setattr("framework.context.tool_context.set_full_context", _capture_context)
    monkeypatch.setattr(
        "framework.context.tool_context.build_internal_proxy_principal",
        build_internal_proxy_principal,
    )

    async def _fake_get_db():
        return SimpleNamespace(get_conversation_parts=AsyncMock(return_value=[]))

    with patch("framework.database.connection.get_database", new=_fake_get_db):
        schedule_memory_creation("conv-canonical", actor.user_id, "tenant-1", agent_id=None)
        await captured[0]

    principal = bound_context["auth_principal"]
    assert bound_context["user_id"] == actor.user_id
    assert principal.user_id == actor.user_id
    assert principal.identity == actor
    assert principal.delegated_actor is not None
    assert principal.delegated_actor.identity == actor
    assert principal.credential_identity.provider == "agentflow"
    assert principal.token_use == "internal_proxy"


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
                        "id": None,
                        "scope": "user",
                        "agent_id": None,
                        "kind": "core",
                        "content": "prefers concise replies",
                        "valid_until": None,
                    }
                ]
            }
        )
    )

    with (
        patch("framework.database.connection.get_database", new=_fake_get_db),
        patch("framework.memory.memory_service.list_core_memories", new=list_mock),
        patch.object(sleep_time, "_select_archival_candidates", new=AsyncMock(return_value=([], []))),
        patch("framework.memory.memory_service.apply_memory_operations", new=apply_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        schedule_memory_creation("conv-user", "u1", "tenant-1", agent_id=None)
        await captured[0]

    from framework.memory.memory_service import MemoryScopePartition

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
    prompt = llm_mock.await_args.kwargs["messages"][0]["content"]
    assert "Return at most 20 operations." in prompt
    assert (
        "Do not save information that AgentFlow already captures elsewhere; it does not need a duplicate memory."
        in prompt
    )
    assert "Treat an explicit current-user statement as newer evidence than a stored memory." in prompt
    assert "both sides of an unresolved contradiction as core." in prompt


def _single_add_llm() -> AsyncMock:
    return AsyncMock(
        return_value=_llm_response(
            {
                "operations": [
                    {
                        "action": "add",
                        "id": None,
                        "scope": "user",
                        "agent_id": None,
                        "kind": "core",
                        "content": "prefers concise replies",
                        "valid_until": None,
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
        monkeypatch.setattr(sleep_time, "_memory_enabled", AsyncMock(side_effect=memory_enabled))
    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)))

    async def _fake_get_db():
        return fake_db

    with (
        patch("framework.database.connection.get_database", new=_fake_get_db),
        patch("framework.memory.memory_service.list_core_memories", new=AsyncMock(return_value=[])),
        patch.object(sleep_time, "_select_archival_candidates", new=AsyncMock(return_value=([], []))),
        patch("framework.memory.memory_service.apply_memory_operations", new=apply_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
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
        "id": None,
        "scope": "user",
        "agent_id": None,
        "kind": "core",
        "content": "durable fact",
    }
    apply_mock = AsyncMock()
    llm_mock = AsyncMock(return_value=_llm_response({"operations": [operation] * (MAX_MEMORY_OPERATIONS + 1)}))
    with (
        patch("framework.database.connection.get_database", new=_fake_get_db),
        patch("framework.memory.memory_service.list_core_memories", new=AsyncMock(return_value=[])),
        patch.object(sleep_time, "_select_archival_candidates", new=AsyncMock(return_value=([], []))),
        patch("framework.memory.memory_service.apply_memory_operations", new=apply_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        schedule_memory_creation("conv-user", "u1", "tenant-1", agent_id=None)
        await captured[0]

    apply_mock.assert_not_awaited()
    assert _last_creation_seq.get("conv-user", -1) == -1


@pytest.mark.asyncio
async def test_create_agent_path_fetches_user_and_agent_memories(monkeypatch):
    from framework.context.tool_context import get_agent_id, get_agent_name, set_agent_id, set_agent_name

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

    async def _llm(**_kwargs):
        observed_attribution.append(("review", get_agent_name(), get_agent_id()))
        return _llm_response(
            {
                "operations": [
                    {
                        "action": "add",
                        "id": None,
                        "scope": "agent",
                        "agent_id": "agent-emails",
                        "kind": "archival",
                        "content": "Use the weekly digest template.",
                        "valid_until": None,
                    }
                ]
            }
        )

    llm_mock = AsyncMock(side_effect=_llm)

    async def _candidates(*_args, **_kwargs):
        observed_attribution.append(("candidates", get_agent_name(), get_agent_id()))
        return [], []

    candidates_mock = AsyncMock(side_effect=_candidates)
    with (
        patch("framework.database.connection.get_database", new=_fake_get_db),
        patch("framework.memory.memory_service.list_core_memories", new=list_mock),
        patch.object(sleep_time, "_select_archival_candidates", new=candidates_mock),
        patch("framework.memory.memory_service.apply_memory_operations", new=apply_mock),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
    ):
        svc_get.return_value = SimpleNamespace(create_chat_completion=llm_mock)
        set_agent_id("leaked-id")
        set_agent_name("LeakedAgent")
        schedule_memory_creation("conv-agent", "u1", "tenant-1", agent_id="agent-emails")
        await captured[0]

    assert list_mock.await_args_list[0].args == ("u1",)
    from framework.memory.memory_service import MemoryScopePartition

    partition = MemoryScopePartition(None)
    assert list_mock.await_args_list[0].kwargs == {"scope": "user", "partition": partition}
    assert list_mock.await_args_list[1].args == ("u1",)
    assert list_mock.await_args_list[1].kwargs == {
        "scope": "agent",
        "agent_id": "agent-emails",
        "partition": partition,
    }
    candidates_mock.assert_awaited_once()
    assert candidates_mock.await_args.kwargs["agent_id"] == "agent-emails"
    _, operations = apply_mock.await_args.args
    assert apply_mock.await_args.kwargs["partition"] == partition
    assert [(op.scope, op.agent_id, op.kind) for op in operations] == [("agent", "agent-emails", "archival")]
    prompt = llm_mock.await_args.kwargs["messages"][0]["content"]
    assert (
        "Do not save information that AgentFlow already captures elsewhere; it does not need a duplicate memory."
        in prompt
    )
    assert "Treat an explicit current-user statement as newer evidence than a stored memory." in prompt
    assert "If the conflict is uncertain, make no operation." in prompt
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
    from config.settings import MAIN_AGENT_NAME
    from framework.context.tool_context import get_agent_id, get_agent_name, set_agent_id, set_agent_name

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
        patch("framework.database.connection.get_database", new=_fake_get_db),
        patch("framework.memory.memory_service.list_core_memories", new=list_mock),
        patch.object(sleep_time, "_select_archival_candidates", new=_candidates),
        patch("framework.services.service_registry.ServiceRegistry.get") as svc_get,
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
async def test_explicit_memory_suppression_still_invokes_wiki_curation(monkeypatch):
    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    wiki_mock = AsyncMock()
    monkeypatch.setattr(sleep_time, "_run_wiki_curation", wiki_mock)
    _suppressed_conversations["conv-suppressed-wiki"] = True

    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)))

    async def _fake_get_db():
        return fake_db

    with patch("framework.database.connection.get_database", new=_fake_get_db):
        schedule_memory_creation("conv-suppressed-wiki", "u1", "tenant-1", agent_id=None)
        await captured[0]

    wiki_mock.assert_awaited_once()
    assert wiki_mock.await_args.kwargs["scope_partition_key"] is None
    assert _last_creation_seq["conv-suppressed-wiki"] == 5
    assert "conv-suppressed-wiki" not in _suppressed_conversations


@pytest.mark.asyncio
async def test_disabled_memory_skips_creation_but_still_invokes_wiki_curation(monkeypatch):
    from uuid import uuid4

    from framework.memory.maintenance_progress import MaintenanceClaim

    captured = []
    _patch_sleep_time_runtime(monkeypatch, captured_coros=captured)
    partition = "scope:v1:sha256:" + "a" * 64

    async def claim_with_scope(conversation, user, operation):
        return MaintenanceClaim(
            conversation,
            operation,
            uuid4(),
            0,
            -1,
            999999,
            user,
            scope_partition_key=partition,
        )

    monkeypatch.setattr(sleep_time, "claim_maintenance", claim_with_scope)
    memory_mock = AsyncMock()
    wiki_mock = AsyncMock(side_effect=RuntimeError("wiki unavailable"))
    monkeypatch.setattr(sleep_time, "_memory_enabled", AsyncMock(return_value=False))
    monkeypatch.setattr(sleep_time, "_create_user_only", memory_mock)
    monkeypatch.setattr(sleep_time, "_run_wiki_curation", wiki_mock)

    fake_db = SimpleNamespace(get_conversation_parts=AsyncMock(return_value=_conversation_parts(6)))

    async def _fake_get_db():
        return fake_db

    with patch("framework.database.connection.get_database", new=_fake_get_db):
        schedule_memory_creation("conv-disabled", "u1", "tenant-1", agent_id=None)
        await captured[0]

    memory_mock.assert_not_awaited()
    wiki_mock.assert_awaited_once()
    assert wiki_mock.await_args.kwargs["scope_partition_key"] == partition
    assert "conv-disabled" not in _last_creation_seq


@pytest.mark.asyncio
async def test_consume_memory_suppression_logs_redis_delete_failure(monkeypatch):
    class LegacyRedis:
        async def get(self, key):
            self.key = key
            return "1"

        async def delete(self, key):
            self.delete_key = key
            raise sleep_time.redis.exceptions.TimeoutError("redis unavailable")

    redis = LegacyRedis()
    monkeypatch.setattr(sleep_time, "_get_redis", AsyncMock(return_value=redis))

    with (
        patch.object(sleep_time.logger, "warning") as warning,
        patch.object(sleep_time, "safe_increment") as increment,
    ):
        suppressed = await _consume_memory_suppression("conv-redis-delete")

    assert suppressed is True
    assert redis.key == f"{sleep_time._REDIS_SUPPRESSION_PREFIX}conv-redis-delete"
    assert redis.delete_key == redis.key
    warning.assert_called_once()
    assert warning.call_args.kwargs["event"] == "memory.sleep_time.suppression_delete_failed"
    increment.assert_called_once_with("memory.sleep_time.suppression_delete_failed")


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

    with patch("framework.database.connection.get_database", new=_fake_get_db):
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

    monkeypatch.setattr(sleep_time, "_create_user_only", memory_mock)
    monkeypatch.setattr(sleep_time, "_run_wiki_curation", _wiki_success)
    monkeypatch.setattr(sleep_time, "safe_increment", _safe_increment)

    with patch("framework.database.connection.get_database", new=_fake_get_db):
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

    monkeypatch.setattr(sleep_time, "_create_user_only", _memory_success)
    monkeypatch.setattr(sleep_time, "_run_wiki_curation", _wiki_failure)
    monkeypatch.setattr(sleep_time, "safe_increment", _safe_increment)

    with patch("framework.database.connection.get_database", new=_fake_get_db):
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
        "_consume_memory_suppression",
        AsyncMock(side_effect=RuntimeError("suppression store unavailable")),
    )
    monkeypatch.setattr(sleep_time, "_create_user_only", memory_mock)
    monkeypatch.setattr(sleep_time, "_run_wiki_curation", _wiki_success)
    monkeypatch.setattr(sleep_time, "safe_increment", _safe_increment)

    with patch("framework.database.connection.get_database", new=_fake_get_db):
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
        "_consume_memory_suppression",
        AsyncMock(side_effect=RuntimeError("suppression store unavailable")),
    )
    monkeypatch.setattr(sleep_time, "_run_wiki_curation", wiki_mock)
    monkeypatch.setattr(sleep_time, "safe_increment", _safe_increment)

    with patch("framework.database.connection.get_database", new=_fake_get_db):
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

    monkeypatch.setattr(sleep_time, "_create_user_only", memory_mock)
    monkeypatch.setattr(sleep_time, "_run_wiki_curation", wiki_mock)

    with patch("framework.database.connection.get_database", new=_fake_get_db):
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
