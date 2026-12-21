"""Join first-use budget and custom API authentication migration branches.

Revision ID: 0239_merge_first_use_api
Revises: 0238_funder_first_use_barrier, 0238_custom_api_auth_probes
"""

revision = "0239_merge_first_use_api"
down_revision = ("0238_funder_first_use_barrier", "0238_custom_api_auth_probes")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    # Both parent migrations own their schema changes; this only joins the graph.
    pass


def downgrade() -> None:
    # Splitting the graph at this revision has no schema changes to undo.
    pass
