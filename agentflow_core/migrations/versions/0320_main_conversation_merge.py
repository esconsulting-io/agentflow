"""Join the integration lineage with upstream conversation scope and identity."""

revision = "0320_main_conversation_merge"
down_revision = ("0319_conversation_usage_index", "0270_principal_display_profiles")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
