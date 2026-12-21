"""Retain the retired monthly-spend revision for databases that applied it.

The revision ID was later reused for the About You migration.  This marker is
intentionally a no-op: current code no longer reads ``llm_monthly_spend``, and
the table is already present on databases that reached the original revision.
Keeping the old ID in the graph lets those databases upgrade normally instead
of requiring a manual ``alembic_version`` edit.
"""

from __future__ import annotations

revision = "0182_llm_monthly_spend"
down_revision = "0181_merge_artifact_mdx_head"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
