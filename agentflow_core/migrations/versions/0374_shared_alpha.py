"""Join the two historical alpha chains after their equivalent DDL is reconciled."""

revision = "0374_shared_alpha"
down_revision = ("0373_remove_openweather_integration", "0280_eval_lab_configurations")
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    """All data operations run in the retained parent revisions."""


def downgrade() -> None:
    raise RuntimeError(
        "A shared alpha cannot be downgraded into divergent histories; restore a verified backup instead"
    )
