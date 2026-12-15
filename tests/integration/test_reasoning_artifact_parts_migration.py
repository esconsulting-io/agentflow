"""Migration 0389 moves stored reasoning into one artifact per turn, and a stored conversation still replays it."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
import os
from uuid import uuid4

from alembic import command
from alembic.config import Config
import pytest
import sqlalchemy as sa

from framework.conversations.history_rebuilder import _HistoryRebuilder
from framework.database.base import ConversationPartData
from framework.llm.model_dispatch import _fence_reasoning_artifacts
from framework.llm.providers.responses import messages_to_responses_input
from framework.llm.reasoning import reasoning_tools_digest
from tests.fixtures.session_database import record_provisioned_database

pytestmark = [pytest.mark.integration, pytest.mark.database]

_BEFORE = "0388_retire_bedrock_claude_eol_models"
_REVISION = "0389_reasoning_artifact_parts"
_CONVERSATION = "conv-reasoning"
_ROOT = "root-1"
_OPENAI = "openai/gpt-5.4"
_CLAUDE = "anthropic/claude-sonnet-4-6"
_SCOPE = "scope-platform"
# 3,264 + 16.2 * 100 bytes: the measured size of an item that cost 100 reasoning tokens.
_CIPHERTEXT = "x" * 4884
_ITEMS = [{"id": "rs_1", "encrypted_content": _CIPHERTEXT, "summary": [], "next_call_id": "call_1"}]
_BLOCKS = [{"type": "thinking", "thinking": "compare", "signature": "sig"}]
_FIXED_TIME = "2026-01-01T00:00:00"

_PARTS = [
    ("p1", "user", 1, {"content": "find the record"}, {}),
    (
        "p2",
        "tool_request",
        2,
        {"call_id": "call_1", "parent_call_id": _ROOT, "tool_name": "lookup", "input_data": {"q": "x"}},
        {"reasoning_items": {"model": _OPENAI, "items": _ITEMS}},
    ),
    (
        "p3",
        "tool_response",
        3,
        {"call_id": "call_1", "parent_call_id": _ROOT, "tool_name": "lookup", "output_data": {"id": 42}},
        {},
    ),
    ("p4", "agent_text", 4, {"content": "Record 42.", "call_id": _ROOT}, {"final_response": True}),
    ("p5", "user", 5, {"content": "and the next one?"}, {}),
    (
        "p6",
        "agent_text",
        6,
        {"content": "Record 43.", "call_id": "root-2"},
        {"thinking_blocks": _BLOCKS, "reasoning_provenance": {"model": _CLAUDE}, "final_response": True},
    ),
    (
        "p7",
        "agent_text",
        7,
        {"content": "legacy", "call_id": "root-3"},
        {"thinking_blocks": _BLOCKS, "thought_signature": "gemini-sig"},
    ),
]


def _insert_fixture(connection: sa.Connection) -> None:
    connection.execute(
        sa.text(
            "INSERT INTO conversations (id, title, origin_type, extra_metadata, created_at, updated_at) "
            "VALUES (:id, 'Reasoning', 'user_chat', '{}'::jsonb, :at, :at)"
        ),
        {"id": _CONVERSATION, "at": _FIXED_TIME},
    )
    for part_id, part_type, seq, columns, extra in _PARTS:
        values = {
            "id": part_id,
            "part_type": part_type,
            "seq": seq,
            "content": columns.get("content"),
            "call_id": columns.get("call_id"),
            "parent_call_id": columns.get("parent_call_id"),
            "tool_name": columns.get("tool_name"),
            "input_data": json.dumps(columns["input_data"]) if "input_data" in columns else None,
            "output_data": json.dumps(columns["output_data"]) if "output_data" in columns else None,
            "status": "completed" if part_type in {"tool_request", "tool_response"} else None,
            "extra": json.dumps(extra),
            "at": _FIXED_TIME,
        }
        connection.execute(
            sa.text(
                """
                INSERT INTO conversation_parts (id, conversation_id, part_type, seq, content, call_id,
                                                parent_call_id, root_call_id, tool_name, input_data, output_data,
                                                status, started_at, extra_metadata)
                VALUES (:id, 'conv-reasoning', :part_type, :seq, :content, :call_id, :parent_call_id, 'root-1',
                        :tool_name, CAST(:input_data AS jsonb), CAST(:output_data AS jsonb), :status, :at,
                        CAST(:extra AS jsonb))
                """
            ),
            values,
        )
    # The disposable database seeds only the columns the migration reads: the usage
    # rows' charge envelope and budget subject are not under test.
    connection.exec_driver_sql(
        "ALTER TABLE llm_usage_events DROP CONSTRAINT llm_usage_events_execution_charge_envelope_check"
    )
    connection.exec_driver_sql("ALTER TABLE llm_usage_events DISABLE TRIGGER USER")
    for model in (_OPENAI, _CLAUDE):
        connection.execute(
            sa.text(
                """
                INSERT INTO llm_usage_events (tenant_name, principal_type, conversation_id, call_id, provider,
                                              model_name, pricing_version, billing_scope_id)
                VALUES ('tenant', 'user', :conversation_id, :call_id, :provider, :model, 'v1', :scope)
                """
            ),
            {
                "conversation_id": _CONVERSATION,
                "call_id": _ROOT,
                "provider": model.split("/", 1)[0],
                "model": model,
                "scope": _SCOPE,
            },
        )


def _extra_by_part(connection: sa.Connection) -> dict[str, dict]:
    return dict(
        connection.execute(sa.text("SELECT id, extra_metadata FROM conversation_parts ORDER BY seq")).tuples().all()
    )


def _parts(connection: sa.Connection) -> list[ConversationPartData]:
    rows = connection.execute(
        sa.text(
            "SELECT id, conversation_id, part_type, seq, content, call_id, parent_call_id, root_call_id, tool_name, "
            "input_data, output_data, status, started_at, extra_metadata FROM conversation_parts ORDER BY seq"
        )
    ).mappings()
    return [ConversationPartData(**row) for row in rows]


@contextmanager
def _database_before_revision() -> Iterator[tuple[Config, sa.Engine]]:
    admin_url = sa.make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+psycopg")
    name = f"reasoning_artifacts_{uuid4().hex}"
    admin = sa.create_engine(admin_url, isolation_level="AUTOCOMMIT")
    engine = sa.create_engine(admin_url.set(database=name))
    config = Config("alembic.ini")
    config.attributes["database_url"] = admin_url.set(database=name).render_as_string(hide_password=False)
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
        record_provisioned_database(name)
        command.upgrade(config, _BEFORE)
        yield config, engine
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.dispose()


def test_stored_conversation_replays_every_turn_after_upgrade() -> None:
    with _database_before_revision() as (config, engine):
        with engine.begin() as connection:
            _insert_fixture(connection)
        command.upgrade(config, _REVISION)
        with engine.connect() as connection:
            migrated = _extra_by_part(connection)
            parts = _parts(connection)
        command.downgrade(config, _BEFORE)
        with engine.connect() as connection:
            restored = _extra_by_part(connection)
        command.upgrade(config, _REVISION)
        with engine.connect() as connection:
            assert _extra_by_part(connection) == migrated

    assert migrated["p2"] == {
        "reasoning_artifact": {
            "provenance": {"model": _OPENAI, "account": _SCOPE, "tools_digest": None},
            "reasoning_items": {"items": _ITEMS, "reasoning_tokens": 100},
        }
    }
    assert migrated["p6"] == {
        "final_response": True,
        "reasoning_artifact": {
            "provenance": {"model": _CLAUDE, "account": _SCOPE, "tools_digest": None},
            "thinking_blocks": _BLOCKS,
        },
    }
    # Signed blocks with no recorded model and per-row Gemini signatures name no model: nothing may replay them.
    assert migrated["p7"] == {}
    assert restored["p2"] == {"reasoning_items": {"model": _OPENAI, "items": _ITEMS}}
    assert restored["p6"] == {
        "final_response": True,
        "thinking_blocks": _BLOCKS,
        "reasoning_provenance": {"model": _CLAUDE},
    }

    # The stored conversation rebuilds and the first turn's encrypted reasoning replays at the second user turn.
    history = _HistoryRebuilder(conversation_id=_CONVERSATION, parent_call_id=None, all_parts=parts).run()
    tools_digest = reasoning_tools_digest(None)
    for message in history:
        _fence_reasoning_artifacts(
            message, target_model=_OPENAI, provider_account=_SCOPE, tools_digest=tools_digest, response_metadata={}
        )
    replayed = [item for item in messages_to_responses_input(history, model=_OPENAI) if item.get("type") == "reasoning"]
    assert [item["id"] for item in replayed] == ["rs_1"]
    assert replayed[0]["encrypted_content"] == _CIPHERTEXT
    assert history[-1]["role"] == "assistant" and "thinking_blocks" not in history[-1]
