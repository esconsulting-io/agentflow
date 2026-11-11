"""Make agent_tools the authoritative agent tool assignment state.

Revision ID: 0123_agent_tool_assignment_authority
Revises: 0122_merge_goal_execution_heads
Create Date: 2026-07-09
"""

import logging

from alembic import op
import sqlalchemy as sa

revision = "0123_agent_tool_assignment_authority"
down_revision = "0122_merge_goal_execution_heads"
branch_labels = None
depends_on = None
backward_compatible = False
logger = logging.getLogger("alembic.runtime.migration")


def upgrade() -> None:
    # Existing rows do not record whether a tenant changed them. Conservatively
    # classify them as user-owned so the first post-migration convergence cannot
    # undo a real tenant choice. Newly seeded defaults opt into system_default.
    op.add_column(
        "agent_tools",
        sa.Column("assignment_source", sa.String(length=32), server_default="user", nullable=False),
    )
    op.create_check_constraint(
        "check_agent_tools_assignment_source",
        "agent_tools",
        "assignment_source IN ('system_default', 'user')",
    )

    # Assignment configuration has one exact shape everywhere it is consumed.
    # Normalize legacy NULLs, retain the historical NOT NULL contract, and fail
    # migration on any non-object JSON instead of repairing malformed values.
    config_backfill = op.get_bind().exec_driver_sql("UPDATE agent_tools SET config = '{}'::jsonb WHERE config IS NULL")
    logger.info("Backfilled %s NULL agent-tool config row(s)", config_backfill.rowcount)
    disabled_reason_cleanup = op.get_bind().exec_driver_sql(
        "UPDATE agent_tools SET config = config - 'disabled_reason' WHERE config ? 'disabled_reason'"
    )
    logger.info("Removed %s obsolete agent-tool disabled marker(s)", disabled_reason_cleanup.rowcount)
    op.alter_column("agent_tools", "config", nullable=False)
    op.create_check_constraint(
        "check_agent_tools_config_object",
        "agent_tools",
        "jsonb_typeof(config) = 'object'",
    )

    # Old writers could create names that did not exist in the canonical tools
    # catalog. Those rows have never been executable; remove them before making
    # the catalog relationship enforceable.
    orphan_delete = op.get_bind().exec_driver_sql(
        "DELETE FROM agent_tools WHERE tool_name NOT IN (SELECT name FROM tools)"
    )
    logger.info("Removed %s non-executable orphan agent-tool assignment row(s)", orphan_delete.rowcount)
    op.create_foreign_key(
        "fk_agent_tools_tool_name_tools_name",
        "agent_tools",
        "tools",
        ["tool_name"],
        ["name"],
        ondelete="CASCADE",
        onupdate="CASCADE",
    )


def downgrade() -> None:
    op.drop_constraint("fk_agent_tools_tool_name_tools_name", "agent_tools", type_="foreignkey")
    op.drop_constraint("check_agent_tools_config_object", "agent_tools", type_="check")
    op.drop_constraint("check_agent_tools_assignment_source", "agent_tools", type_="check")
    op.drop_column("agent_tools", "assignment_source")
