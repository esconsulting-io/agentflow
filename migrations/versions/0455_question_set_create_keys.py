"""Retain per-user question-set create keys in each tenant database."""

from alembic import op
import sqlalchemy as sa

revision = "0455_question_set_create_keys"
down_revision = "0454_daily_usage_durations"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "evaluation_question_set_create_receipts",
        sa.Column("owner_user_id", sa.String(255), primary_key=True),
        sa.Column("idempotency_key", sa.String(128), primary_key=True),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column(
            "question_set_id",
            sa.String(255),
            sa.ForeignKey("evaluation_question_sets.id", ondelete="SET NULL", deferrable=True, initially="DEFERRED"),
        ),
        sa.UniqueConstraint("question_set_id", name="uq_question_set_create_receipt_set"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE evaluation_question_set_create_receipts IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM evaluation_question_set_create_receipts) THEN
                RAISE EXCEPTION 'Cannot drop question set create receipts while keys are retained';
            END IF;
        END;
        $$
    """)
    op.drop_table("evaluation_question_set_create_receipts")
