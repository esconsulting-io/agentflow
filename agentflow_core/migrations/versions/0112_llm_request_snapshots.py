"""Durable LLM request-input snapshots (migration 0112).

AgentFlow already persists model *outputs* (``conversation_parts``) and a
per-call usage row (``llm_usage_events``), but not the assembled *request*
input: the system/developer prefix as sent, the serialized tool schema, and the
agent-built message array before provider-specific transport decorations. These
two tables close that gap with a content-addressed, minimal design enqueued via
the same outbox path as the usage event.

- ``llm_request_blobs`` is content-addressed: the SHA-256 of the (redacted,
  serialized) content is the primary key and the gzip-compressed bytes are the
  value. The prompt prefix and tool schema repeat near-identically across the
  thousands of calls in a single conversation, so deduplicating on hash keeps
  storage flat. Writers upsert with ``ON CONFLICT (hash) DO NOTHING``.
- ``llm_request_snapshots`` carries one row per LLM call, keyed by the same
  ``usage_event_key`` the usage event uses, plus the hashes that point into
  ``llm_request_blobs``. Message bodies are NOT stored — only ``messages_hash``
  — because they already live in ``conversation_parts`` and are reconstructed
  on read. ``call_id`` is indexed for the debug read path.

Like ``llm_usage_events`` (migration ``0029``), these are RAW-SQL tables with no
ORM model and no hard FK to ``llm_usage_events`` (which has only a partial
unique index on ``(tenant_name, usage_event_key)``, not a constraint a FK could
reference). The ``usage_event_key`` linkage is logical, matching the loose
coupling that table already uses for ``conversation_id`` / ``call_id``.

Revision ID: 0112_llm_request_snapshots
Revises: 0111_goal_continuation_wait_hardening
Create Date: 2026-06-29
"""

from alembic import op
import sqlalchemy as sa

revision = "0112_llm_request_snapshots"
down_revision = "0111_goal_continuation_wait_hardening"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS llm_request_blobs (
                hash        BYTEA PRIMARY KEY,
                content     BYTEA NOT NULL,
                byte_size   INTEGER NOT NULL,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
    )

    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS llm_request_snapshots (
                usage_event_key  TEXT PRIMARY KEY,
                call_id          TEXT NULL,
                system_hash      BYTEA NOT NULL,
                tools_hash       BYTEA NULL,
                messages_hash    BYTEA NOT NULL,
                params           JSONB NOT NULL DEFAULT '{}'::jsonb,
                created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
    )

    # Debug read path looks rows up by call_id; partial because background /
    # ad-hoc calls may carry a NULL call_id.
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS llm_request_snapshots_call_id_idx "
            "ON llm_request_snapshots (call_id) WHERE call_id IS NOT NULL;"
        )
    )
    # TTL prune scans by age.
    op.execute(
        sa.text("CREATE INDEX IF NOT EXISTS llm_request_snapshots_created_idx ON llm_request_snapshots (created_at);")
    )
    # Orphan-blob sweep probes each blob hash against both reference columns; one
    # index per column keeps the reaper's per-column NOT EXISTS branches indexed.
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS llm_request_snapshots_system_hash_idx ON llm_request_snapshots (system_hash);"
        )
    )
    op.execute(
        sa.text(
            "CREATE INDEX IF NOT EXISTS llm_request_snapshots_tools_hash_idx "
            "ON llm_request_snapshots (tools_hash) WHERE tools_hash IS NOT NULL;"
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS llm_request_snapshots_tools_hash_idx;"))
    op.execute(sa.text("DROP INDEX IF EXISTS llm_request_snapshots_system_hash_idx;"))
    op.execute(sa.text("DROP INDEX IF EXISTS llm_request_snapshots_created_idx;"))
    op.execute(sa.text("DROP INDEX IF EXISTS llm_request_snapshots_call_id_idx;"))
    op.execute(sa.text("DROP TABLE IF EXISTS llm_request_snapshots;"))
    op.execute(sa.text("DROP TABLE IF EXISTS llm_request_blobs;"))
