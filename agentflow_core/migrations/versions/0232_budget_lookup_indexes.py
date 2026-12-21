"""Restore accounting lookup performance for tenants already through 0231."""

from migrations.budget_lookup_indexes import ensure_budget_lookup_indexes

revision = "0232_budget_lookup_indexes"
down_revision = "0231_legacy_attempt_cutoff"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    ensure_budget_lookup_indexes()


def downgrade() -> None:
    # Additive performance indexes are compatible with 0230/0231. Keep them on
    # application rollback rather than reintroducing admission timeouts.
    pass
