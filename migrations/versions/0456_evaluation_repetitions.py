"""Persist the frozen repetition layout for every evaluation run."""

from alembic import op
import sqlalchemy as sa

revision = "0456_evaluation_repetitions"
down_revision = "0455_question_set_create_keys"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column("evaluation_runs", sa.Column("trials_per_question", sa.Integer(), nullable=False, server_default="1"))
    op.execute("""UPDATE evaluation_runs SET trials_per_question =
        (source_evaluation ->> 'trials_per_question')::integer
        WHERE source_evaluation ->> 'trials_per_question' IN ('2', '3', '4', '5')""")
    op.create_check_constraint("check_evaluation_run_trials", "evaluation_runs", "trials_per_question BETWEEN 1 AND 5")
    op.create_check_constraint(
        "check_evaluation_run_trial_link",
        "evaluation_runs",
        "source_evaluation->>'trials_per_question' IS NULL OR "
        "trials_per_question = (source_evaluation->>'trials_per_question')::integer",
    )


def downgrade() -> None:
    # Dropping this identity would silently turn repeated samples into independent questions.
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM evaluation_runs WHERE trials_per_question > 1) THEN
            RAISE EXCEPTION 'Cannot remove repetition identity while repeated runs exist';
        END IF;
    END $$""")
    op.drop_constraint("check_evaluation_run_trial_link", "evaluation_runs", type_="check")
    op.drop_constraint("check_evaluation_run_trials", "evaluation_runs", type_="check")
    op.drop_column("evaluation_runs", "trials_per_question")
