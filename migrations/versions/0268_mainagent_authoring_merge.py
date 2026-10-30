"""Join MainAgent authoring restoration with the catalog ownership barrier.

This revision changes only the graph. Ownership remains controlled by the
existing operator activation protocol; merging authoring does not activate it.
"""

revision = "0268_mainagent_authoring_merge"
down_revision = ("0266_authoring_owner_merge", "0267_catalog_owner_activation")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
