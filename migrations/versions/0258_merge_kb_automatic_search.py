"""Join KB source custody and opt-in automatic-search migrations.

Preserve both installed revision histories; either branch upgrades through the
other before reaching this shared head.
"""

revision = "0258_merge_kb_automatic_search"
down_revision = ("0257_kb_historical_exposure_merge", "0255_automatic_kb_search")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
