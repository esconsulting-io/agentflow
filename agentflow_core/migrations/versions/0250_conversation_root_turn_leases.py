"""Add root-turn authority without assigning ownership to historical runs.

Revision ID: 0250_conversation_root_turn_leases
Revises: 0249_canonicalize_kb_resource_bindings
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0250_conversation_root_turn_leases"
down_revision = "0249_canonicalize_kb_resource_bindings"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.create_table(
        "conversation_root_turn_leases",
        sa.Column(
            "conversation_id", sa.String(255), sa.ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("generation", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("owner_id", postgresql.UUID(as_uuid=True)),
        sa.Column("attempt_id", sa.String(255)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("generation >= 0", name="check_root_turn_generation_nonnegative"),
        sa.CheckConstraint(
            "(owner_id IS NULL AND attempt_id IS NULL AND expires_at IS NULL) OR "
            "(owner_id IS NOT NULL AND attempt_id IS NOT NULL AND expires_at IS NOT NULL AND generation >= 1)",
            name="check_root_turn_owner_complete",
        ),
        sa.CheckConstraint("attempt_id IS NULL OR btrim(attempt_id) <> ''", name="check_root_turn_attempt_nonempty"),
    )
    op.add_column("conversation_runs", sa.Column("root_turn_generation", sa.BigInteger()))
    op.add_column("conversation_runs", sa.Column("admission_expires_at", sa.DateTime(timezone=True)))
    op.create_check_constraint(
        "check_conversation_run_root_turn_generation",
        "conversation_runs",
        "root_turn_generation IS NULL OR root_turn_generation >= 1",
    )


def downgrade() -> None:
    op.drop_constraint("check_conversation_run_root_turn_generation", "conversation_runs", type_="check")
    op.drop_column("conversation_runs", "admission_expires_at")
    op.drop_column("conversation_runs", "root_turn_generation")
    op.drop_table("conversation_root_turn_leases")
