"""Default new agents to 25 turns without changing existing limits."""

from alembic import op

revision = "0262_agent_default_turns_25"
down_revision = "0261_perf_catalog_merge"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("ALTER TABLE agents ALTER COLUMN max_turns SET DEFAULT 25")


def downgrade() -> None:
    # Restore only the insert default; existing agent limits remain unchanged.
    op.execute("ALTER TABLE agents ALTER COLUMN max_turns SET DEFAULT 10")
