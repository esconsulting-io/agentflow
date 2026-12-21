"""Retain separate evidence when Stop recovers a fenced, inactive producer.

Revision ID: 0393_client_producer_recovery
Revises: 0392_stopped_question_markers
"""

from alembic import op
import sqlalchemy as sa

revision = "0393_client_producer_recovery"
down_revision = "0392_stopped_question_markers"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("client_request_execution_admissions", sa.Column("producer_recovered_at", sa.DateTime(timezone=True)))
    op.drop_constraint("ck_client_request_admission_stop_proof", "client_request_execution_admissions", type_="check")
    op.create_check_constraint(
        "ck_client_request_admission_stop_proof",
        "client_request_execution_admissions",
        "stop_confirmed_at IS NULL OR "
        "((drained_at IS NOT NULL OR producer_recovered_at IS NOT NULL) "
        "AND (execution_started_at IS NULL OR stop_job_id IS NOT NULL))",
    )


def downgrade() -> None:
    """Keep recovery evidence and its supporting constraint on application rollback."""
