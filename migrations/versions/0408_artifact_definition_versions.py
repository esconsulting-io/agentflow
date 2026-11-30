"""Retain superseded authored artifact definitions without changing assignments or instances."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0408_artifact_definition_versions"
down_revision = "0407_tool_definition_versions"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("artifacts", sa.Column("revision", sa.Integer(), nullable=False, server_default="1"))
    op.create_check_constraint("ck_artifacts_revision", "artifacts", "revision > 0")
    op.create_table(
        "artifact_definition_versions",
        sa.Column(
            "artifact_type_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("artifacts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("document", postgresql.JSONB(), nullable=False),
        sa.Column("superseded_by_user_id", sa.String(255)),
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("revision > 0", name="ck_artifact_definition_versions_revision"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT FROM artifact_definition_versions)")):
        raise RuntimeError("A populated artifact history must be retained before downgrade")
    op.drop_table("artifact_definition_versions")
    op.drop_constraint("ck_artifacts_revision", "artifacts", type_="check")
    op.drop_column("artifacts", "revision")
