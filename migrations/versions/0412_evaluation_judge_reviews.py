"""Keep attributed human reviews of exact product judge attempts."""

from alembic import op
import sqlalchemy as sa

revision = "0412_evaluation_judge_reviews"
down_revision = "0411_agent_definition_versions"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "evaluation_judge_reviews",
        sa.Column(
            "judge_attempt_id",
            sa.String(255),
            sa.ForeignKey("evaluation_judge_attempts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("annotator_id", sa.String(255), nullable=False),
        sa.Column("verdict", sa.String(4), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("revision > 0 AND verdict IN ('pass', 'fail')", name="ck_evaluation_judge_review"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT FROM evaluation_judge_reviews)")):
        raise RuntimeError("Export and retain human judge reviews before downgrade")
    op.drop_table("evaluation_judge_reviews")
