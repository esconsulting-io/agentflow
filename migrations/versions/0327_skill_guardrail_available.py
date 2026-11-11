"""Skills and guardrails carry one ``available`` switch.

A guardrail is available only when it both ran for the tenant (``enabled``) and was offered in the catalog
(``available_in_catalog``), so a guardrail that did not run stays off.
"""

from alembic import op
import sqlalchemy as sa

revision = "0327_skill_guardrail_available"
down_revision = "0326_slack_workspace_access"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.drop_index("idx_skills_enabled_active", table_name="skills")
    op.alter_column("skills", "enabled", new_column_name="available")
    op.create_index("idx_skills_available_active", "skills", ["available", "is_active"])

    op.drop_index("idx_guardrails_available_active", table_name="guardrails")
    op.add_column("guardrails", sa.Column("available", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.execute("UPDATE guardrails SET available = (enabled AND available_in_catalog)")
    op.drop_column("guardrails", "enabled")
    op.drop_column("guardrails", "default_enabled")
    op.drop_column("guardrails", "available_in_catalog")
    op.create_index("idx_guardrails_available_active", "guardrails", ["available", "is_active"])


def downgrade() -> None:
    op.drop_index("idx_guardrails_available_active", table_name="guardrails")
    op.add_column(
        "guardrails", sa.Column("available_in_catalog", sa.Boolean(), nullable=False, server_default=sa.true())
    )
    op.add_column("guardrails", sa.Column("default_enabled", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("guardrails", sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.execute("UPDATE guardrails SET enabled = available, available_in_catalog = available")
    op.drop_column("guardrails", "available")
    op.create_index("idx_guardrails_available_active", "guardrails", ["available_in_catalog", "is_active"])

    op.drop_index("idx_skills_available_active", table_name="skills")
    op.alter_column("skills", "available", new_column_name="enabled")
    op.create_index("idx_skills_enabled_active", "skills", ["enabled", "is_active"])
