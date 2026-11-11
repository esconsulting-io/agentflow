"""Join catalog readiness with the current prompt ownership migration lineage."""

revision = "0261_perf_catalog_merge"
down_revision = ("0252_tenant_catalog_readiness", "0260_prompt_block_owner_scope")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
