"""Let a chat priced at zero bind a zero hold to its funder authority.

Without a binding, the attempt dispatches unbound and forces the authority into
a rebuild that blocks every enforced dispatch until recovery completes.
Settlement still records the provider's actual charge against the binding.
"""

from alembic import op

revision = "0241_zero_priced_bindings"
down_revision = "0240_optional_installation"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("funder_attempt_bindings_ceiling_usd_check", "funder_attempt_bindings", type_="check")
    op.create_check_constraint(
        "funder_attempt_bindings_ceiling_usd_check",
        "funder_attempt_bindings",
        "ceiling_usd >= 0 AND ceiling_usd <= 90071992.54740991 AND ceiling_usd = trunc(ceiling_usd, 8)",
        # Looser than the old check, so existing rows need no validation scan
        # under ACCESS EXCLUSIVE.
        postgresql_not_valid=True,
    )
    op.execute("SET LOCAL lock_timeout = DEFAULT")


def downgrade() -> None:
    # Preserve the expanded constraint: old writers still satisfy it, and
    # deleting zero-hold bindings would drop settled accounting history.
    pass
