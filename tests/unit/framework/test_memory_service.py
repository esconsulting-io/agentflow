from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from framework.database.base import MemoryData
from framework.memory import memory_service
from framework.memory.memory_service import MemoryOperation

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

TEST_MEMORY_ID = "00000000-0000-4000-8000-000000000001"
TEST_OTHER_MEMORY_ID = "00000000-0000-4000-8000-000000000002"


def _make_memory(
    content: str = "test",
    kind: str = "core",
    scope: str = "user",
    agent_id: str | None = None,
    memory_id: str = TEST_MEMORY_ID,
) -> MemoryData:
    return MemoryData(
        id=memory_id,
        owner_user_id="u1",
        scope=scope,
        agent_id=agent_id,
        kind=kind,
        content=content,
        created_at="2026-01-01T00:00:00",
        updated_at="2026-01-01T00:00:00",
        deleted_at=None,
    )


async def test_create_memory_validates_kind():
    with pytest.raises(ValueError, match="invalid kind 'scratch'"):
        await memory_service.create_memory("u1", "x", "scratch")  # type: ignore[arg-type]


async def test_create_memory_validates_scope_agent_id():
    with pytest.raises(ValueError, match="requires agent_id"):
        await memory_service.create_memory("u1", "x", scope="agent")

    with pytest.raises(ValueError, match="requires agent_id"):
        await memory_service.create_memory("u1", "x", scope="agent", agent_id=" agent-x ")

    with pytest.raises(ValueError, match="agent_id is only valid"):
        await memory_service.create_memory("u1", "x", scope="user", agent_id="agent-x")


async def test_create_memory_rejects_oversized_content():
    with pytest.raises(ValueError, match="core memory cannot exceed 4000 characters"):
        await memory_service.create_memory("u1", "x" * 4001, "core")


async def test_create_memory_inserts_one_row_and_invalidates_cache():
    mock_db = AsyncMock()
    mock_db.create_memory = AsyncMock(return_value=_make_memory(content="new"))

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache") as mock_inv,
    ):
        result = await memory_service.create_memory("u1", "new", "core")

    mock_db.create_memory.assert_awaited_once_with(
        "u1",
        "user",
        None,
        "core",
        "new",
        content_embedding=None,
        source_conversation_id=None,
        valid_until=None,
    )
    assert result.content == "new"
    mock_inv.assert_called_once_with(user_id="u1")


async def test_create_archival_memory_stamps_source_and_stores_valid_until_as_utc():
    mock_db = AsyncMock()
    mock_db.find_nearest_archival = AsyncMock(return_value=None)
    mock_db.create_memory = AsyncMock(return_value=_make_memory(content="launch", kind="archival"))
    valid_until = datetime(2026, 8, 1, 12, tzinfo=timezone(timedelta(hours=-4)))

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "embed_memory_contents", new=AsyncMock(return_value=[[0.1, 0.2]])),
        patch.object(memory_service, "invalidate_user_prompt_block_cache"),
    ):
        await memory_service.create_memory(
            "u1",
            "launch",
            "archival",
            source_conversation_id="conv-source",
            valid_until=valid_until,
        )

    mock_db.create_memory.assert_awaited_once_with(
        "u1",
        "user",
        None,
        "archival",
        "launch",
        content_embedding=[0.1, 0.2],
        source_conversation_id="conv-source",
        valid_until=datetime(2026, 8, 1, 16),
    )


async def test_core_memory_rejects_valid_until_before_database_access():
    with (
        patch.object(memory_service, "get_database", new_callable=AsyncMock) as mock_get_database,
        pytest.raises(ValueError, match="only supported for archival memory"),
    ):
        await memory_service.create_memory(
            "u1",
            "durable preference",
            "core",
            valid_until=datetime(2026, 8, 1, tzinfo=timezone.utc),
        )

    mock_get_database.assert_not_awaited()


async def test_create_memory_archival_near_duplicate_updates_in_place():
    mock_db = AsyncMock()
    mock_db.find_nearest_archival = AsyncMock(return_value=(TEST_OTHER_MEMORY_ID, 0.97))
    mock_db.update_memory = AsyncMock(return_value=_make_memory(content="acme", kind="archival"))

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "embed_memory_contents", new=AsyncMock(return_value=[[0.1, 0.2]])),
        patch.object(memory_service, "invalidate_user_prompt_block_cache"),
    ):
        result = await memory_service.create_memory("u1", "acme", "archival")

    mock_db.find_nearest_archival.assert_awaited_once_with(
        "u1", scope="user", agent_id=None, query_embedding=[0.1, 0.2]
    )
    mock_db.update_memory.assert_awaited_once_with(
        "u1",
        TEST_OTHER_MEMORY_ID,
        content="acme",
        kind="archival",
        content_embedding=[0.1, 0.2],
        source_conversation_id=None,
        valid_until=None,
        set_valid_until=True,
    )
    mock_db.create_memory.assert_not_called()
    assert result.kind == "archival"


async def test_create_memory_archival_below_threshold_inserts_new_row():
    mock_db = AsyncMock()
    mock_db.find_nearest_archival = AsyncMock(return_value=(TEST_OTHER_MEMORY_ID, 0.5))
    mock_db.create_memory = AsyncMock(return_value=_make_memory(content="acme", kind="archival"))

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "embed_memory_contents", new=AsyncMock(return_value=[[0.1, 0.2]])),
        patch.object(memory_service, "invalidate_user_prompt_block_cache"),
    ):
        await memory_service.create_memory("u1", "acme", "archival")

    mock_db.create_memory.assert_awaited_once_with(
        "u1",
        "user",
        None,
        "archival",
        "acme",
        content_embedding=[0.1, 0.2],
        source_conversation_id=None,
        valid_until=None,
    )
    mock_db.update_memory.assert_not_called()


async def test_create_memory_core_skips_dedup_probe():
    mock_db = AsyncMock()
    mock_db.create_memory = AsyncMock(return_value=_make_memory(content="x", kind="core"))

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache"),
    ):
        await memory_service.create_memory("u1", "x", "core")

    mock_db.find_nearest_archival.assert_not_called()


async def test_update_memory_uses_existing_kind_for_content_validation():
    mock_db = AsyncMock()
    mock_db.get_memory = AsyncMock(return_value=_make_memory(kind="core"))
    mock_db.update_memory = AsyncMock(return_value=_make_memory(content="new", kind="core"))

    with patch.object(memory_service, "get_database", return_value=mock_db):
        result = await memory_service.update_memory("u1", TEST_MEMORY_ID, content="new")

    mock_db.get_memory.assert_awaited_once_with("u1", TEST_MEMORY_ID)
    mock_db.update_memory.assert_awaited_once_with(
        "u1",
        TEST_MEMORY_ID,
        content="new",
        kind=None,
        content_embedding=None,
        valid_until=None,
        set_valid_until=True,
    )
    assert result is not None
    assert result.content == "new"


async def test_update_memory_canonicalizes_uuid_before_db_calls():
    raw_memory_id = f"{{{TEST_MEMORY_ID.upper()}}}"
    mock_db = AsyncMock()
    mock_db.get_memory = AsyncMock(return_value=_make_memory(kind="core"))
    mock_db.update_memory = AsyncMock(return_value=_make_memory(content="new", kind="core"))

    with patch.object(memory_service, "get_database", return_value=mock_db):
        result = await memory_service.update_memory("u1", raw_memory_id, content="new")

    mock_db.get_memory.assert_awaited_once_with("u1", TEST_MEMORY_ID)
    mock_db.update_memory.assert_awaited_once_with(
        "u1",
        TEST_MEMORY_ID,
        content="new",
        kind=None,
        content_embedding=None,
        valid_until=None,
        set_valid_until=True,
    )
    assert result is not None
    assert result.content == "new"


async def test_update_memory_missing_row_returns_none_before_content_validation():
    mock_db = AsyncMock()
    mock_db.get_memory = AsyncMock(return_value=None)

    with patch.object(memory_service, "get_database", return_value=mock_db):
        result = await memory_service.update_memory("u1", TEST_MEMORY_ID, content="x")

    assert result is None
    mock_db.update_memory.assert_not_called()


async def test_update_memory_kind_only_validates_existing_content_against_new_kind():
    mock_db = AsyncMock()
    mock_db.get_memory = AsyncMock(return_value=_make_memory(content="x" * 4001, kind="archival"))

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        pytest.raises(ValueError, match="core memory cannot exceed 4000 characters"),
    ):
        await memory_service.update_memory("u1", TEST_MEMORY_ID, kind="core")

    mock_db.update_memory.assert_not_called()


async def test_update_memory_rejects_malformed_id_before_db_call():
    mock_db = AsyncMock()

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        pytest.raises(ValueError, match="memory_id must be a UUID string"),
    ):
        await memory_service.update_memory("u1", "not-a-uuid", content="new")

    mock_db.update_memory.assert_not_called()


async def test_update_memory_rejects_noop_before_db_call():
    mock_db = AsyncMock()

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        pytest.raises(ValueError, match="at least one of content, kind, or valid_until is required"),
    ):
        await memory_service.update_memory("u1", TEST_MEMORY_ID)

    mock_db.get_memory.assert_not_called()
    mock_db.update_memory.assert_not_called()


async def test_update_archival_memory_can_clear_valid_until():
    existing = _make_memory(kind="archival")
    existing.valid_until = datetime(2026, 8, 1)
    mock_db = AsyncMock()
    mock_db.get_memory = AsyncMock(return_value=existing)
    mock_db.update_memory = AsyncMock(return_value=existing)

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "embed_memory_contents", new_callable=AsyncMock) as embed_mock,
    ):
        await memory_service.update_memory(
            "u1",
            TEST_MEMORY_ID,
            valid_until=None,
            set_valid_until=True,
        )

    embed_mock.assert_not_awaited()
    mock_db.update_memory.assert_awaited_once_with(
        "u1",
        TEST_MEMORY_ID,
        content=None,
        kind=None,
        content_embedding=None,
        valid_until=None,
        set_valid_until=True,
    )


async def test_delete_memory_invalidates_cache_only_when_deleted():
    mock_db = AsyncMock()
    mock_db.delete_memory = AsyncMock(return_value=False)

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache") as mock_inv,
    ):
        assert await memory_service.delete_memory("u1", TEST_MEMORY_ID) is False
    mock_inv.assert_not_called()

    mock_db.delete_memory = AsyncMock(return_value=True)
    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache") as mock_inv,
    ):
        assert await memory_service.delete_memory("u1", TEST_MEMORY_ID) is True
    mock_inv.assert_called_once_with(user_id="u1")


async def test_list_memories_validates_scope():
    with pytest.raises(ValueError, match="agent_id is only valid"):
        await memory_service.list_memories("u1", scope="all", agent_id="agent-x")


async def test_format_memory_contents_adds_bullets_for_prompt_only():
    rendered = memory_service.format_memory_contents(
        [
            _make_memory("prefers concise replies"),
            _make_memory("- already bulleted"),
        ]
    )
    assert rendered == "- prefers concise replies\n- already bulleted"


async def test_format_memory_contents_respects_prompt_budget():
    rendered = memory_service.format_memory_contents(
        [
            _make_memory("12345"),
            _make_memory("67890"),
        ],
        max_chars=10,
    )

    assert len(rendered) <= 10
    assert rendered == "- 12345"


async def test_format_memory_contents_includes_rows_that_exactly_fit_budget():
    rendered = memory_service.format_memory_contents(
        [_make_memory("12345"), _make_memory("67890")],
        max_chars=15,
    )

    assert rendered == "- 12345\n- 67890"


async def test_format_memory_contents_omits_oversized_row_without_partial_content():
    rendered = memory_service.format_memory_contents(
        [_make_memory("x" * 100), _make_memory("ok", memory_id=TEST_OTHER_MEMORY_ID)],
        max_chars=8,
    )

    assert rendered == "- ok"


async def test_apply_memory_operations_add_update_delete():
    mock_db = AsyncMock()
    mock_db.get_memories = AsyncMock(
        return_value=[
            _make_memory("current", kind="core"),
            _make_memory("other", memory_id=TEST_OTHER_MEMORY_ID),
        ]
    )
    mock_db.apply_memory_operations = AsyncMock(
        return_value=[
            _make_memory("added"),
            _make_memory("updated"),
        ]
    )

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache") as mock_inv,
    ):
        result = await memory_service.apply_memory_operations(
            "u1",
            [
                MemoryOperation(action="add", kind="core", content="added"),
                MemoryOperation(action="update", id=TEST_MEMORY_ID, content="updated"),
                MemoryOperation(action="delete", id=TEST_OTHER_MEMORY_ID),
            ],
        )

    mutations = mock_db.apply_memory_operations.await_args.args[1]
    assert [(mutation.action, mutation.id, mutation.content) for mutation in mutations] == [
        ("add", None, "added"),
        ("update", TEST_MEMORY_ID, "updated"),
        ("delete", TEST_OTHER_MEMORY_ID, None),
    ]
    assert [memory.content for memory in result] == ["added", "updated"]
    mock_db.get_memories.assert_awaited_once_with("u1", [TEST_MEMORY_ID, TEST_OTHER_MEMORY_ID])
    mock_inv.assert_called_once_with(user_id="u1")


async def test_apply_memory_operations_stamps_conversation_source_and_expiry():
    mock_db = AsyncMock()
    mock_db.find_nearest_archival_batch = AsyncMock(return_value={})
    mock_db.apply_memory_operations = AsyncMock(return_value=[_make_memory("launch", kind="archival")])
    valid_until = datetime(2026, 8, 1, tzinfo=timezone.utc)

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "embed_memory_contents", new=AsyncMock(return_value=[[0.1, 0.2]])),
        patch.object(memory_service, "invalidate_user_prompt_block_cache"),
    ):
        await memory_service.apply_memory_operations(
            "u1",
            [MemoryOperation(action="add", kind="archival", content="launch", valid_until=valid_until)],
            source_conversation_id="conv-source",
        )

    mutation = mock_db.apply_memory_operations.await_args.args[1][0]
    assert mutation.source_conversation_id == "conv-source"
    assert mutation.valid_until == datetime(2026, 8, 1)


async def test_apply_memory_operations_archival_add_dedups_to_existing_row():
    mock_db = AsyncMock()
    mock_db.find_nearest_archival_batch = AsyncMock(return_value={0: (TEST_OTHER_MEMORY_ID, 0.95)})
    mock_db.apply_memory_operations = AsyncMock(return_value=[_make_memory("acme", kind="archival")])

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "embed_memory_contents", new=AsyncMock(return_value=[[0.1, 0.2]])),
        patch.object(memory_service, "invalidate_user_prompt_block_cache"),
    ):
        await memory_service.apply_memory_operations(
            "u1",
            [MemoryOperation(action="add", kind="archival", content="acme")],
        )

    probes = mock_db.find_nearest_archival_batch.await_args.args[1]
    assert [(probe.operation_index, probe.scope, probe.agent_id, probe.query_embedding) for probe in probes] == [
        (0, "user", None, [0.1, 0.2])
    ]
    mutations = mock_db.apply_memory_operations.await_args.args[1]
    assert [(m.action, m.id, m.content, m.content_embedding, m.dedup_redirect) for m in mutations] == [
        ("update", TEST_OTHER_MEMORY_ID, "acme", [0.1, 0.2], True)
    ]


async def test_apply_memory_operations_archival_add_inserts_below_threshold():
    mock_db = AsyncMock()
    mock_db.find_nearest_archival_batch = AsyncMock(return_value={0: (TEST_OTHER_MEMORY_ID, 0.4)})
    mock_db.apply_memory_operations = AsyncMock(return_value=[_make_memory("acme", kind="archival")])

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "embed_memory_contents", new=AsyncMock(return_value=[[0.1, 0.2]])),
        patch.object(memory_service, "invalidate_user_prompt_block_cache"),
    ):
        await memory_service.apply_memory_operations(
            "u1",
            [MemoryOperation(action="add", kind="archival", content="acme", scope="agent", agent_id="agent-x")],
        )

    # Scope is threaded strictly through to the nearest-row probe.
    probes = mock_db.find_nearest_archival_batch.await_args.args[1]
    assert [(probe.scope, probe.agent_id, probe.query_embedding) for probe in probes] == [
        ("agent", "agent-x", [0.1, 0.2])
    ]
    mutations = mock_db.apply_memory_operations.await_args.args[1]
    assert [(m.action, m.id, m.dedup_redirect) for m in mutations] == [("add", None, False)]


async def test_apply_memory_operations_batches_dedup_and_reserves_targets_in_input_order():
    mock_db = AsyncMock()
    mock_db.find_nearest_archival_batch = AsyncMock(
        return_value={
            0: (TEST_OTHER_MEMORY_ID, 0.97),
            1: (TEST_OTHER_MEMORY_ID, 0.96),
        }
    )
    mock_db.apply_memory_operations = AsyncMock(return_value=[])

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(
            memory_service,
            "embed_memory_contents",
            new=AsyncMock(return_value=[[0.1, 0.2], [0.3, 0.4]]),
        ),
        patch.object(memory_service, "invalidate_user_prompt_block_cache"),
    ):
        await memory_service.apply_memory_operations(
            "u1",
            [
                MemoryOperation(action="add", kind="archival", content="first"),
                MemoryOperation(action="add", kind="archival", content="second"),
            ],
        )

    mock_db.find_nearest_archival_batch.assert_awaited_once()
    mutations = mock_db.apply_memory_operations.await_args.args[1]
    assert [(mutation.action, mutation.id, mutation.dedup_redirect) for mutation in mutations] == [
        ("update", TEST_OTHER_MEMORY_ID, True),
        ("add", None, False),
    ]


async def test_apply_memory_operations_rejects_batches_above_safe_cap_before_database_access():
    mock_db = AsyncMock()
    operations = [
        MemoryOperation(action="add", kind="core", content=f"fact {index}")
        for index in range(memory_service.MAX_MEMORY_OPERATIONS + 1)
    ]

    with (
        patch.object(memory_service, "get_database", return_value=mock_db) as get_database,
        pytest.raises(ValueError, match="memory operations cannot exceed 20 items"),
    ):
        await memory_service.apply_memory_operations("u1", operations)

    get_database.assert_not_called()


async def test_apply_memory_operations_canonicalizes_mutation_ids():
    raw_memory_id = f"{{{TEST_MEMORY_ID.upper()}}}"
    mock_db = AsyncMock()
    mock_db.get_memories = AsyncMock(return_value=[_make_memory("current", kind="core")])
    mock_db.apply_memory_operations = AsyncMock(return_value=[_make_memory("updated")])

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "invalidate_user_prompt_block_cache"),
    ):
        await memory_service.apply_memory_operations(
            "u1",
            [MemoryOperation(action="update", id=raw_memory_id, content="updated")],
        )

    mock_db.get_memories.assert_awaited_once_with("u1", [TEST_MEMORY_ID])
    mutations = mock_db.apply_memory_operations.await_args.args[1]
    assert mutations[0].id == TEST_MEMORY_ID


async def test_apply_memory_operations_preflights_before_first_write():
    mock_db = AsyncMock()
    mock_db.get_memories = AsyncMock(return_value=[_make_memory("x" * 4001, kind="archival")])
    mock_db.apply_memory_operations = AsyncMock()

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        pytest.raises(ValueError, match="core memory cannot exceed 4000 characters"),
    ):
        await memory_service.apply_memory_operations(
            "u1",
            [
                MemoryOperation(action="add", kind="core", content="added"),
                MemoryOperation(action="update", id=TEST_MEMORY_ID, kind="core"),
            ],
        )

    mock_db.apply_memory_operations.assert_not_awaited()


async def test_apply_memory_operations_rejects_missing_existing_row_before_write():
    mock_db = AsyncMock()
    mock_db.get_memories = AsyncMock(return_value=[])
    mock_db.apply_memory_operations = AsyncMock()

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        pytest.raises(ValueError, match="target not found"),
    ):
        await memory_service.apply_memory_operations(
            "u1",
            [MemoryOperation(action="update", id=TEST_MEMORY_ID, content="updated")],
        )

    mock_db.apply_memory_operations.assert_not_awaited()


async def test_apply_memory_operations_rejects_duplicate_existing_row_targets():
    mock_db = AsyncMock()

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        pytest.raises(ValueError, match="duplicate memory operation"),
    ):
        await memory_service.apply_memory_operations(
            "u1",
            [
                MemoryOperation(action="update", id=TEST_MEMORY_ID, content="updated", kind="core"),
                MemoryOperation(action="delete", id=TEST_MEMORY_ID),
            ],
        )

    mock_db.get_memories.assert_not_called()


async def test_apply_memory_operations_rejects_scope_mismatch_before_write():
    mock_db = AsyncMock()
    mock_db.get_memories = AsyncMock(return_value=[_make_memory(scope="agent", agent_id="agent-x")])

    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        pytest.raises(ValueError, match="scope does not match existing row"),
    ):
        await memory_service.apply_memory_operations(
            "u1",
            [MemoryOperation(action="delete", id=TEST_MEMORY_ID, scope="user")],
        )

    mock_db.apply_memory_operations.assert_not_called()


async def test_recall_archival_threads_embedding_and_min_score_to_db_layer():
    mock_db = AsyncMock()
    mock_db.recall_archival_memories = AsyncMock(return_value=[])
    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "embed_memory_query", new=AsyncMock(return_value=[0.1, 0.2])) as mock_embed,
    ):
        await memory_service.recall_archival("u1", "acme", agent_id="agent-x", limit=5, min_score=0.1)

    mock_embed.assert_awaited_once_with("acme")
    mock_db.recall_archival_memories.assert_awaited_once_with(
        "u1",
        "acme",
        agent_id="agent-x",
        limit=5,
        min_score=0.1,
        query_embedding=[0.1, 0.2],
    )


async def test_recall_archival_degrades_to_keyword_only_on_embedding_failure():
    mock_db = AsyncMock()
    mock_db.recall_archival_memories = AsyncMock(return_value=[])
    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "embed_memory_query", new=AsyncMock(side_effect=RuntimeError("embedder down"))),
    ):
        # The failure must not propagate — recall degrades to keyword-only.
        result = await memory_service.recall_archival("u1", "acme", limit=5)

    assert result == []
    _, kwargs = mock_db.recall_archival_memories.await_args
    assert kwargs["query_embedding"] is None


async def test_recall_archival_empty_query_skips_embedding():
    mock_db = AsyncMock()
    mock_db.recall_archival_memories = AsyncMock(return_value=[])
    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "embed_memory_query", new=AsyncMock()) as mock_embed,
    ):
        await memory_service.recall_archival("u1", "   ", limit=5)

    mock_embed.assert_not_awaited()
    args, _ = mock_db.recall_archival_memories.await_args
    assert args[1] == ""
    _, kwargs = mock_db.recall_archival_memories.await_args
    assert kwargs["query_embedding"] is None


async def test_recall_archival_matches_preserve_scope_metadata():
    from framework.memory.recall import ArchivalRecallMatch

    mock_db = AsyncMock()
    mock_db.recall_archival_memories = AsyncMock(
        return_value=[
            ArchivalRecallMatch(
                id=TEST_MEMORY_ID,
                scope="agent",
                agent_id="agent-x",
                kind="archival",
                content="acme renewal",
                score=0.6,
                updated_at="2026-01-01T00:00:00",  # type: ignore[arg-type]
            )
        ]
    )
    with (
        patch.object(memory_service, "get_database", return_value=mock_db),
        patch.object(memory_service, "embed_memory_query", new=AsyncMock(return_value=[0.1, 0.2])),
    ):
        matches = await memory_service.recall_archival_matches("u1", "acme", agent_id="agent-x")

    assert matches is not None
    assert [(match.id, match.scope, match.agent_id, match.content, match.score) for match in matches] == [
        (TEST_MEMORY_ID, "agent", "agent-x", "acme renewal", 0.6)
    ]
