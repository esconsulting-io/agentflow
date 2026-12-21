"""Add the A2MDX artifact definition contract without retiring legacy render specs.

Existing ``render_spec`` / ``example_content`` rows remain readable forever so
archived artifact instances in conversation history never lose their renderer.
New A2MDX rows use ``mdx_source`` / ``example_data`` instead, and a row may use
at most one definition family.

Revision ID: 0154_artifacts_mdx_definition
Revises: 0153_memory_source_and_valid_until
Create Date: 2026-07-23
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0154_artifacts_mdx_definition"
down_revision = "0153_memory_source_and_valid_until"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column("artifacts", sa.Column("mdx_source", sa.Text(), nullable=True))
    op.add_column("artifacts", sa.Column("example_data", postgresql.JSONB(), nullable=True))
    op.create_check_constraint(
        "ck_artifacts_mdx_no_streaming",
        "artifacts",
        "mdx_source IS NULL OR supports_streaming = false",
    )
    op.create_check_constraint(
        "ck_artifacts_mdx_example_pair",
        "artifacts",
        "(mdx_source IS NULL) = (example_data IS NULL)",
    )
    op.create_check_constraint(
        "ck_artifacts_one_definition",
        "artifacts",
        "NOT (render_spec IS NOT NULL AND mdx_source IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_artifacts_one_definition", "artifacts", type_="check")
    op.drop_constraint("ck_artifacts_mdx_example_pair", "artifacts", type_="check")
    op.drop_constraint("ck_artifacts_mdx_no_streaming", "artifacts", type_="check")
    op.drop_column("artifacts", "example_data")
    op.drop_column("artifacts", "mdx_source")


__all__ = ["revision", "down_revision", "branch_labels", "depends_on", "upgrade", "downgrade"]
