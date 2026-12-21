"""Join KB source custody and upstream historical exposure migrations.

Both branches may already be installed. Preserve their revision identities and
upgrade either installation by applying the other branch before this merge.
"""

revision = "0257_kb_historical_exposure_merge"
down_revision = ("0256_legacy_attempt_hold", "0253_historical_exclusions")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
