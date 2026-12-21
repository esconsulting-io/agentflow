"""Store the catalog, memory and wiki tables' timestamps as timestamptz (CQ-038, rulebook DATA-2).

The existing naive values are UTC wall-clock times. With the session time zone pinned to UTC, PostgreSQL converts
``timestamp`` to ``timestamptz`` (and back) as a binary-compatible change: the table is not rewritten and each value
keeps its instant, exactly as ``USING col AT TIME ZONE 'UTC'`` would, but without the rewrite that USING forces.
Indexes on a converted column are rebuilt under the ALTER's lock; these are catalog-sized tables, plus memories and
wiki pages, which are written per user action rather than per request.

The previous release compares these columns with naive datetimes, so it cannot run against the new types.
"""

from alembic import op

revision = "0464_catalog_timestamptz"
down_revision = "0476_promote_jsonb_keys"
branch_labels = None
depends_on = None
backward_compatible = False

_CREATED_UPDATED = ("created_at", "updated_at")
_COLUMNS: dict[str, tuple[str, ...]] = {
    "agents": _CREATED_UPDATED,
    "agent_artifacts": _CREATED_UPDATED,
    "agent_guardrails": _CREATED_UPDATED,
    "agent_knowledge_bases": _CREATED_UPDATED,
    "agent_skills": _CREATED_UPDATED,
    "agent_subagents": _CREATED_UPDATED,
    "agent_tools": _CREATED_UPDATED,
    "artifacts": _CREATED_UPDATED,
    "guardrails": _CREATED_UPDATED,
    # deleted_at is the legacy column 0468's trigger derives as naive UTC from archived_at; it stays naive until
    # the contract revision drops it.
    "llm_configurations": _CREATED_UPDATED,
    "memories": ("created_at", "updated_at", "valid_until"),
    "mention_types": _CREATED_UPDATED,
    "prompt_blocks": _CREATED_UPDATED,
    "prompt_configs": _CREATED_UPDATED,
    "skill_files": _CREATED_UPDATED,
    "skills": _CREATED_UPDATED,
    "tools": ("created_at", "updated_at", "archived_at"),
    "user_settings": _CREATED_UPDATED,
    "wiki_pages": _CREATED_UPDATED,
    "wiki_page_versions": ("created_at", "updated_at", "recorded_at"),
}


def _retype(target: str) -> None:
    # A UTC session time zone makes timestamp <-> timestamptz binary-compatible (no table rewrite).
    op.execute("SELECT set_config('TimeZone', 'UTC', true)")
    for table, columns in _COLUMNS.items():
        changes = ", ".join(f"ALTER COLUMN {column} TYPE {target}" for column in columns)
        op.execute(f"ALTER TABLE {table} {changes}")


def upgrade() -> None:
    _retype("timestamptz")


def downgrade() -> None:
    _retype("timestamp")
