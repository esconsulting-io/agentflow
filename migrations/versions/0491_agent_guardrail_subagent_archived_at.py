"""Expand: ``agent_guardrails/agent_subagents.archived_at`` becomes the link's lifecycle column (CQ-093).

An agent's guardrail instance and a parent's sub-agent link were live while ``is_active``; removing one cleared the
flag and re-adding set it again on the same row (a guardrail instance keeps its settings). This expand step adds
``archived_at timestamptz`` to both tables (NULL = linked, set = removed; the row stays so a removal is remembered),
backfills it from the flag (``updated_at`` is the last time the flag moved), and installs a BEFORE INSERT OR UPDATE
trigger per table that keeps ``is_active`` derived from it for the previous release:

- a writer that sets ``archived_at`` (this release) wins; ``is_active`` is derived from it;
- a writer that leaves ``archived_at`` alone but changes ``is_active`` (the previous release during a rolling deploy)
  moves ``archived_at`` to match.

Each ``is_active`` index is rebuilt (concurrently) as a live-link index WHERE ``archived_at IS NULL`` on the column
readers look links up by: ``agent_guardrails (agent_id)`` replaces the plain ``(is_active)`` index, and
``agent_subagents (parent_id)`` replaces the composite ``(parent_id, is_active)`` one. With the trigger each covers
the rows its flag index selected. No ``ON CONFLICT`` arbiter involves ``is_active``: every upsert targets the
``(agent_id, guardrail_id)`` or ``(parent_id, child_id)`` primary key, which this step leaves alone, so no old index
has to survive the expand. A later contract revision drops ``is_active`` and the triggers.

Revision ID: 0491_agent_guardrail_subagent_archived_at
Revises: 0487_agent_knowledge_base_archived_at
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0491_agent_guardrail_subagent_archived_at"
down_revision = "0487_agent_knowledge_base_archived_at"
branch_labels = None
depends_on = None
backward_compatible = True

# Per table: (live index, the is_active index it replaces), each as (name, CREATE statement).
_INDEXES = {
    "agent_guardrails": (
        (
            "idx_agent_guardrails_live",
            "CREATE INDEX CONCURRENTLY idx_agent_guardrails_live ON agent_guardrails (agent_id) "
            "WHERE archived_at IS NULL",
        ),
        (
            "idx_agent_guardrails_active",
            "CREATE INDEX CONCURRENTLY idx_agent_guardrails_active ON agent_guardrails (is_active)",
        ),
    ),
    "agent_subagents": (
        (
            "idx_agent_subagents_live",
            "CREATE INDEX CONCURRENTLY idx_agent_subagents_live ON agent_subagents (parent_id) "
            "WHERE archived_at IS NULL",
        ),
        (
            "idx_agent_subagents_active",
            "CREATE INDEX CONCURRENTLY idx_agent_subagents_active ON agent_subagents (parent_id, is_active)",
        ),
    ),
}
_TABLES = tuple(_INDEXES)


def _function(table: str) -> str:
    return f"{table}_sync_archived_at"


def upgrade() -> None:
    for table in _TABLES:
        function = _function(table)
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS archived_at timestamptz")
        op.execute(f"UPDATE {table} SET archived_at = updated_at WHERE archived_at IS NULL AND NOT is_active")
        op.execute(
            f"""
            CREATE OR REPLACE FUNCTION {function}() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'INSERT' THEN
                    IF NEW.archived_at IS NULL AND NOT NEW.is_active THEN
                        NEW.archived_at := now();
                    END IF;
                ELSIF NEW.archived_at IS NOT DISTINCT FROM OLD.archived_at
                      AND NEW.is_active IS DISTINCT FROM OLD.is_active THEN
                    NEW.archived_at := CASE WHEN NEW.is_active THEN NULL ELSE now() END;
                END IF;
                NEW.is_active := NEW.archived_at IS NULL;
                RETURN NEW;
            END;
            $$
            """
        )
        op.execute(f"DROP TRIGGER IF EXISTS {function} ON {table}")
        op.execute(
            f"CREATE TRIGGER {function} BEFORE INSERT OR UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION {function}()"
        )
    for table in _TABLES:
        live, legacy = _INDEXES[table]
        create_index_concurrently(*live)
        drop_index_concurrently(legacy[0])


def downgrade() -> None:
    for table in _TABLES:
        function = _function(table)
        op.execute(f"DROP TRIGGER IF EXISTS {function} ON {table}")
        op.execute(f"DROP FUNCTION IF EXISTS {function}()")
        op.execute(f"UPDATE {table} SET is_active = (archived_at IS NULL)")
    for table in _TABLES:
        live, legacy = _INDEXES[table]
        create_index_concurrently(*legacy)
        drop_index_concurrently(live[0])
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS archived_at")
