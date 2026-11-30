"""Retain the exact rubric and serialization contract used by each judge attempt."""

from alembic import op

revision = "0390_evaluation_judge_contract"
down_revision = "0389_kb_purge_receipts"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE evaluation_judge_attempts ADD COLUMN judge_contract jsonb")
    op.execute("""
        ALTER TABLE evaluation_judge_attempts ADD CONSTRAINT check_evaluation_judge_contract_object
        CHECK (judge_contract IS NULL OR jsonb_typeof(judge_contract) = 'object')
    """)


def downgrade() -> None:
    # Historical null means unknown; never invent provenance or discard retained receipts on application rollback.
    pass
