"""Rename every non-junction PK column to ``id``.

The repo has 10 tables whose primary key is named ``<resource>_id`` rather
than the Rails/Django-convention ``id``:

- ``agents.agent_id``
- ``artifact_instances.artifact_id``
- ``attachments.attachment_id``
- ``batch_jobs.job_id``
- ``cached_results.cache_id``
- ``conversation_parts.part_id``
- ``conversations.conversation_id``
- ``execution_metrics.metric_id``
- ``scheduled_wakeups.wakeup_id``
- ``tools.tool_id``

Newer tables (``skills``, ``knowledge_bases``, ``artifacts`` type catalog,
``kb_documents``, ``memory_blocks``, ``user_settings``, ``prompt_configs``,
``llm_configurations``, ``scheduled_jobs``, ``persistence_outbox``) already
use ``id``. This migration completes the convention across the owner side
of every table.

Junction tables (``agent_skills``, ``agent_knowledge_bases``,
``agent_artifacts``, ``agent_tools``, ``agent_subagents``, ``batch_job_items``,
``skill_files``) keep their composite-PK columns named after the FK they
reference — that's the correct convention for join tables.

FK columns on referencing tables stay their current name (they're FKs,
not PKs). Postgres tracks FK constraints by OID, not column name, so the
renames don't require reconstructing any FK. The ORM and every raw SQL
call site are updated in the same PR.

Revision ID: 0028_normalize_pk_columns_to_id
Revises: 0027_persistence_outbox
Create Date: 2026-04-22
"""

from alembic import op
import sqlalchemy as sa

revision = "0028_normalize_pk_columns_to_id"
down_revision = "0027_persistence_outbox"
branch_labels = None
depends_on = None
backward_compatible = False


# ``(table, old_pk_column)``. ``new_pk_column`` is always ``id``.
_RENAMES: tuple[tuple[str, str], ...] = (
    ("agents", "agent_id"),
    ("artifact_instances", "artifact_id"),
    ("attachments", "attachment_id"),
    ("batch_jobs", "job_id"),
    ("cached_results", "cache_id"),
    ("conversation_parts", "part_id"),
    ("conversations", "conversation_id"),
    ("execution_metrics", "metric_id"),
    ("scheduled_wakeups", "wakeup_id"),
    ("tools", "tool_id"),
)


def upgrade() -> None:
    # Postgres column rename is a catalog-only operation — O(1), no row
    # rewrite, no table-level lock beyond a brief metadata catch. Index
    # names on the renamed column keep working unchanged.
    for table, old in _RENAMES:
        op.execute(sa.text(f'ALTER TABLE "{table}" RENAME COLUMN "{old}" TO id'))


def downgrade() -> None:
    for table, old in _RENAMES:
        op.execute(sa.text(f'ALTER TABLE "{table}" RENAME COLUMN id TO "{old}"'))
