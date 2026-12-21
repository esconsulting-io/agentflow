"""Retain nullable cap intent separately from immutable enforcement documents.

Existing versions remain unknown: effective amounts cannot prove whether an
administrator saved that amount explicitly or reset to the registered default.
"""

from alembic import op
import sqlalchemy as sa

revision = "0346_budget_cap_intent"
down_revision = "0345_mcp_oauth_resource"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "budget_policy_versions",
        sa.Column("cap_override_known", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("budget_policy_versions", sa.Column("cap_override_usd", sa.Numeric(20, 8), nullable=True))
    op.create_check_constraint(
        "budget_policy_versions_cap_override_check",
        "budget_policy_versions",
        "cap_override_usd IS NULL OR "
        "(cap_override_known AND cap_override_usd >= 0 AND cap_override_usd < 'Infinity'::numeric)",
    )


def downgrade() -> None:
    # Only saved-intent metadata is lost; effective policy/history is retained.
    op.drop_constraint("budget_policy_versions_cap_override_check", "budget_policy_versions", type_="check")
    op.drop_column("budget_policy_versions", "cap_override_usd")
    op.drop_column("budget_policy_versions", "cap_override_known")
