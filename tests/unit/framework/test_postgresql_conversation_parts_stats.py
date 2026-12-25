from __future__ import annotations

from datetime import datetime
from typing import Any

from agentflow_core.database.base import (
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR,
    CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR,
    DatabaseConfig,
)
from agentflow_core.database.conversation_recovery import ConversationStreamStore
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.execution_contract import EXECUTION_REQUEST_PART_TYPES, PENDING_EXECUTION_STATUSES


class _MappingResult:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    def one(self) -> dict[str, Any]:
        if self._row is None:
            raise AssertionError("expected one row")
        return self._row

    def first(self) -> dict[str, Any] | None:
        return self._row


class _ExecuteResult:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    def mappings(self) -> _MappingResult:
        return _MappingResult(self._row)


class _Session:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        return None

    async def execute(self, stmt: Any, params: dict[str, Any]) -> _ExecuteResult:
        self.calls.append((str(stmt), params))
        return _ExecuteResult(self._row)


class _SessionFactory:
    def __init__(self, session: _Session) -> None:
        self.session = session

    def __call__(self) -> _Session:
        return self.session


def _db_with_session(session: _Session) -> PostgreSQLSessionPool:
    db = PostgreSQLSessionPool(DatabaseConfig(database_type="postgresql", connection_string="postgresql://test"))
    db._async_session_factory = _SessionFactory(session)  # type: ignore[assignment]
    return db


async def test_get_conversation_parts_stats_uses_single_active_parts_aggregate() -> None:
    latest_time = datetime(2026, 6, 11, 12, 0, 0)
    session = _Session(
        {
            "type_counts": {"user": 1, AGENT_TEXT_PART_TYPE: 1},
            "total": 2,
            "latest_time": latest_time,
            "max_seq": 3,
            "streaming_text_count": 1,
            "streaming_text_signature": "stream-hash",
            "pending_execution_count": 1,
            "pending_collaboration": False,
            "pending_rows": [
                {
                    "id": "tool_call_1",
                    "seq": 2,
                    "status": "running",
                    "output_data": {"b": 2, "a": 1},
                }
            ],
        }
    )
    db = _db_with_session(session)

    stats = await ConversationStreamStore(db).get_conversation_parts_stats("conv_1")

    assert len(session.calls) == 1
    sql, params = session.calls[0]
    normalized_sql = " ".join(sql.split())
    assert "WITH active AS" in normalized_sql
    assert "FROM conversation_parts WHERE conversation_id = :conversation_id AND replaced_at IS NULL" in normalized_sql
    assert "jsonb_object_agg(part_type, count)" in normalized_sql
    assert "octet_length(COALESCE(content, ''))::text" in normalized_sql
    assert "jsonb_agg(" in normalized_sql
    assert params == {
        "conversation_id": "conv_1",
        "agent_text_type": AGENT_TEXT_PART_TYPE,
        "execution_request_types": list(EXECUTION_REQUEST_PART_TYPES),
        "pending_statuses": list(PENDING_EXECUTION_STATUSES),
        "field_separator": CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR,
        "row_separator": CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR,
    }
    assert stats["type_counts"] == {"user": 1, AGENT_TEXT_PART_TYPE: 1}
    assert stats["total"] == 2
    assert stats["latest_time"] is latest_time
    assert stats["max_seq"] == 3
    assert stats["streaming_text_signature"] == "stream-hash"
    assert stats["pending_execution_count"] == 1
    assert stats["pending_execution_signature"] is not None


async def test_get_conversation_stream_change_token_uses_scalar_conversation_fields() -> None:
    updated_at = datetime(2026, 6, 11, 12, 0, 0)
    session = _Session(
        {
            "replay_version": 4,
            "updated_at": updated_at,
            "runs_updated_at": None,
            "markers_updated_at": None,
        }
    )
    db = _db_with_session(session)

    token = await ConversationStreamStore(db).get_conversation_stream_change_token("conv_1")

    assert token == {
        "replay_version": 4,
        "updated_at": updated_at,
        "runs_updated_at": None,
        "markers_updated_at": None,
    }
    assert len(session.calls) == 1
    sql, params = session.calls[0]
    normalized_sql = " ".join(sql.split())
    assert "SELECT c.replay_version, c.updated_at" in normalized_sql
    assert "(SELECT cr.updated_at FROM conversation_runs cr" in normalized_sql
    assert "WHERE cr.conversation_id = c.id ORDER BY cr.updated_at DESC, cr.id DESC LIMIT 1)" in normalized_sql
    assert "(SELECT max(cm.updated_at) FROM conversation_markers cm" in normalized_sql
    assert "FROM conversations c WHERE c.id = :conversation_id" in normalized_sql
    assert params == {"conversation_id": "conv_1"}
