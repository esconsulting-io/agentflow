"""Unit tests for PostgreSQL conversation active-generation projection."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.database.base import DatabaseConfig
from framework.database.postgresql import PostgreSQLDatabase


def _make_db() -> PostgreSQLDatabase:
    return PostgreSQLDatabase(
        DatabaseConfig(
            database_type="postgresql",
            connection_string="postgresql+asyncpg://example/db",
        )
    )


def _conversation_row(conversation_id: str) -> SimpleNamespace:
    now = datetime(2026, 4, 26, 12, 0)
    return SimpleNamespace(
        id=conversation_id,
        user_id="auth0|user_test",
        title="Test",
        agent_id="agent_1",
        agent_config=None,
        extra_metadata={},
        source=None,
        source_id=None,
        source_metadata=None,
        last_read_at=None,
        created_at=now,
        updated_at=now,
        is_active=True,
    )


@pytest.mark.asyncio
async def test_list_conversation_data_with_run_flags_marks_busy_rows():
    db = _make_db()
    db._conversation_ids_with_active_agent_run = AsyncMock(return_value={"conv_busy"})
    db._conversation_message_counts = AsyncMock(return_value={"conv_busy": 3, "conv_idle": 0})
    db._conversation_attention_statuses = AsyncMock(return_value={})

    result = await db._list_conversation_data_with_run_flags(
        session=AsyncMock(),
        conversations=[_conversation_row("conv_busy"), _conversation_row("conv_idle")],
    )

    assert [conv.id for conv in result] == ["conv_busy", "conv_idle"]
    assert result[0].has_active_generation is True
    assert result[0].message_count == 3
    assert result[1].has_active_generation is False
    assert result[1].message_count == 0
