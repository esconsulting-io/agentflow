"""Lease detached MCP runs and index bounded orphan/retention sweeps.

Existing workers get the prior30-minute grace period during a rolling upgrade.
No running row is failed by this migration. New workers use short renewable leases.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0443_agent_mcp_run_leases"
down_revision = "0442_integration_action_requests"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("agent_mcp_runs", sa.Column("lease_owner_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column(
        "agent_mcp_runs",
        sa.Column(
            "lease_expires_at",
            sa.DateTime(timezone=True),
            nullable=True,
            server_default=sa.text("now() + interval '30 minutes'"),
        ),
    )
    op.create_check_constraint(
        "check_agent_mcp_runs_running_lease", "agent_mcp_runs", "status <> 'running' OR lease_expires_at IS NOT NULL"
    )
    op.create_index(
        "ix_agent_mcp_runs_lease_expiry",
        "agent_mcp_runs",
        ["lease_expires_at"],
        postgresql_where=sa.text("status = 'running'"),
    )
    op.create_index(
        "ix_agent_mcp_runs_terminal_age",
        "agent_mcp_runs",
        ["updated_at"],
        postgresql_where=sa.text("status <> 'running'"),
    )


def downgrade() -> None:
    op.drop_constraint("check_agent_mcp_runs_running_lease", "agent_mcp_runs", type_="check")
    op.drop_index("ix_agent_mcp_runs_terminal_age", table_name="agent_mcp_runs")
    op.drop_index("ix_agent_mcp_runs_lease_expiry", table_name="agent_mcp_runs")
    op.drop_column("agent_mcp_runs", "lease_expires_at")
    op.drop_column("agent_mcp_runs", "lease_owner_id")
