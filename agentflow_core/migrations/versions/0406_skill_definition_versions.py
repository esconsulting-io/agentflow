"""Preserve previous definitions of authored skills as they are edited."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0406_skill_definition_versions"
down_revision = "0405_core_memory_withdrawals"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "skill_definition_versions",
        sa.Column(
            "skill_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("skills.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("document", postgresql.JSONB(), nullable=False),
        sa.Column("superseded_by_user_id", sa.String(255)),
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("revision > 0", name="ck_skill_definition_versions_revision"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT FROM skill_definition_versions)")):
        raise RuntimeError("A populated skill history must be retained before downgrade")
    op.drop_table("skill_definition_versions")
