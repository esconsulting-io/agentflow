from __future__ import annotations

import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


def test_upgrade_repairs_agent_lab_titles_and_removed_lane_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = importlib.reload(importlib.import_module("migrations.versions.0200_repair_agent_lab_session_data"))
    engine = sa.create_engine(_sync_url())

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                """
                CREATE TEMP TABLE conversations (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    origin_type TEXT NOT NULL,
                    extra_metadata JSONB NOT NULL,
                    updated_at TIMESTAMP NOT NULL
                ) ON COMMIT DROP
                """
            )
        )
        connection.execute(
            sa.text(
                """
                CREATE TEMP TABLE conversation_parts (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    part_type TEXT NOT NULL,
                    seq BIGINT NOT NULL,
                    content TEXT,
                    replaced_at TIMESTAMP,
                    extra_metadata JSONB NOT NULL
                ) ON COMMIT DROP
                """
            )
        )
        session_metadata = json.dumps({"agent_lab": {"record_type": "session", "title_mode": "auto"}})
        legacy_session_metadata = json.dumps({"agent_lab": {"record_type": "session"}})
        manual_metadata = json.dumps({"agent_lab": {"record_type": "session", "title_mode": "manual"}})
        child_metadata = json.dumps({"agent_lab": {"record_type": "child"}})
        conversations = [
            ("auto-short", "New Conversation", "agent_lab", session_metadata),
            ("auto-long", "Agent Lab", "agent_lab", session_metadata),
            ("legacy-missing-mode", "New Conversation", "agent_lab", legacy_session_metadata),
            ("manual", "New Conversation", "agent_lab", manual_metadata),
            ("empty", "New Conversation", "agent_lab", session_metadata),
            ("child", "New Conversation", "agent_lab", child_metadata),
            ("already-titled", "Saved comparison", "agent_lab", session_metadata),
        ]
        connection.execute(
            sa.text(
                """
                INSERT INTO conversations (id, title, origin_type, extra_metadata, updated_at)
                VALUES (:id, :title, :origin_type, CAST(:metadata AS JSONB), '2026-01-01 00:00:00')
                """
            ),
            [
                {"id": id_, "title": title, "origin_type": origin, "metadata": metadata}
                for id_, title, origin, metadata in conversations
            ],
        )
        old_lanes = json.dumps(
            {
                "agent_lab_event": "message",
                "lanes": [
                    {
                        "target_id": "agent-main",
                        "conversation_id": "lane-main",
                        "message_id": "message-main",
                        "content": "Historical response",
                        "observed": True,
                        "recommended": True,
                        "recommended_reason": "Best supported answer",
                    },
                    {
                        "target_id": "agent-research",
                        "conversation_id": "lane-research",
                        "message_id": "message-research",
                        "content": "Historical response",
                        "observed": False,
                    },
                ],
            }
        )
        parts = [
            ("part-short-replaced", "auto-short", 0, "Invisible prompt", "2026-01-02 00:00:00", old_lanes),
            ("part-short-later", "auto-short", 2, "Later prompt", None, old_lanes),
            ("part-short", "auto-short", 1, "Compare these", None, old_lanes),
            ("part-long", "auto-long", 1, "A" * 70, None, old_lanes),
            ("part-legacy", "legacy-missing-mode", 1, "Legacy prompt", None, old_lanes),
            ("part-manual", "manual", 1, "Manual prompt", None, old_lanes),
            ("part-child", "child", 1, "Child prompt", None, old_lanes),
            ("part-titled", "already-titled", 1, "New prompt", None, old_lanes),
            ("part-other", "auto-short", 3, "Not an Agent Lab message", None, json.dumps({"keep": True})),
        ]
        connection.execute(
            sa.text(
                """
                INSERT INTO conversation_parts
                    (id, conversation_id, part_type, seq, content, replaced_at, extra_metadata)
                VALUES (:id, :conversation_id, 'system_event', :seq, :content, :replaced_at, CAST(:metadata AS JSONB))
                """
            ),
            [
                {
                    "id": id_,
                    "conversation_id": conversation_id,
                    "seq": seq,
                    "content": content,
                    "replaced_at": replaced_at,
                    "metadata": metadata,
                }
                for id_, conversation_id, seq, content, replaced_at, metadata in parts
            ],
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()

        titles = dict(connection.execute(sa.text("SELECT id, title FROM conversations")).all())
        updated_at = dict(connection.execute(sa.text("SELECT id, updated_at::text FROM conversations")).all())
        lane_metadata = connection.execute(
            sa.text("SELECT id, extra_metadata FROM conversation_parts ORDER BY id")
        ).all()

    engine.dispose()

    assert titles == {
        "auto-short": "Compare these",
        "auto-long": f"{'A' * 57}...",
        "legacy-missing-mode": "Legacy prompt",
        "manual": "New Conversation",
        "empty": "New Conversation",
        "child": "New Conversation",
        "already-titled": "Saved comparison",
    }
    assert set(updated_at.values()) == {"2026-01-01 00:00:00"}
    expected_lane_metadata = {
        "agent_lab_event": "message",
        "lanes": [
            {
                "target_id": "agent-main",
                "conversation_id": "lane-main",
                "message_id": "message-main",
                "recommended": True,
                "recommended_reason": "Best supported answer",
            },
            {
                "target_id": "agent-research",
                "conversation_id": "lane-research",
                "message_id": "message-research",
            },
        ],
    }
    assert dict(lane_metadata) == {
        "part-child": expected_lane_metadata,
        "part-legacy": expected_lane_metadata,
        "part-long": expected_lane_metadata,
        "part-manual": expected_lane_metadata,
        "part-short": expected_lane_metadata,
        "part-short-replaced": expected_lane_metadata,
        "part-short-later": expected_lane_metadata,
        "part-titled": expected_lane_metadata,
        "part-other": {"keep": True},
    }
