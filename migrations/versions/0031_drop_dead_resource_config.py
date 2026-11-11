"""Drop dead ``config`` JSONB from agent_skills / agent_artifacts / agent_knowledge_bases.

Revision ID: 0031_drop_dead_resource_config
Revises: 0030_tenant_config
Create Date: 2026-04-24

The ``config`` column was added to every agent-resource junction table as a
generic hook for per-assignment overrides. ``_assign_resource`` writes it on
every upsert (always as an empty ``{}`` — no caller ever passes a value), and
``_get_resource_ids`` never reads it. Every endpoint and service call site
relies solely on membership (``agent_id``, ``resource_id``, ``is_active``).
The column is pure write-only storage. Drop it and the dead code path goes
away with it.

``agent_tools.config`` stays — it *is* read (``get_agent_tool_configs``,
``update_agent_tool_config``) and drives per-agent tool scoping.
"""

from alembic import op

revision = "0031_drop_dead_resource_config"
down_revision = "0030_tenant_config"
branch_labels = None
depends_on = None
backward_compatible = False


_TABLES = ("agent_skills", "agent_artifacts", "agent_knowledge_bases")


def upgrade() -> None:
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS config")


def downgrade() -> None:
    for table in _TABLES:
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS config JSONB NOT NULL DEFAULT '{{}}'::jsonb")
