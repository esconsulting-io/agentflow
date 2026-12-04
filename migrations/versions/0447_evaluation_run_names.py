"""Add optional names to evaluation runs.

Revision ID: 0447_evaluation_run_names
Revises: 0446_retire_gpt_image_15
"""

from alembic import op
import sqlalchemy as sa

revision = "0447_evaluation_run_names"
down_revision = "0446_retire_gpt_image_15"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("evaluation_runs", sa.Column("name", sa.String(160), nullable=True))
    op.create_check_constraint(
        "check_evaluation_run_name",
        "evaluation_runs",
        r"name IS NULL OR name ~ '\S'",
    )


def downgrade() -> None:
    op.drop_constraint("check_evaluation_run_name", "evaluation_runs", type_="check")
    op.drop_column("evaluation_runs", "name")
