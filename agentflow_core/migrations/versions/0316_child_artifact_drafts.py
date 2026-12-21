"""Hold a delegated execution's artifacts as drafts until its parent presents them."""

from alembic import op
import sqlalchemy as sa

revision = "0316_child_artifact_drafts"
down_revision = "0315_slack_user_link_state_bot"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column("artifact_instances", sa.Column("draft_owner_call_id", sa.String(255), nullable=True))
    op.add_column("artifact_instances", sa.Column("draft_publisher_call_id", sa.String(255), nullable=True))
    op.add_column("artifact_instances", sa.Column("draft_of_artifact_id", sa.String(36), nullable=True))
    op.add_column("artifact_instances", sa.Column("draft_base_content_hash", sa.String(64), nullable=True))
    op.create_check_constraint(
        "ck_artifact_instances_draft_shape",
        "artifact_instances",
        "(draft_owner_call_id IS NOT NULL OR draft_publisher_call_id IS NULL) "
        "AND (draft_of_artifact_id IS NULL) = (draft_base_content_hash IS NULL) "
        "AND (draft_of_artifact_id IS NULL OR draft_owner_call_id IS NOT NULL)",
    )
    op.create_index(
        "idx_artifact_instances_draft_owner",
        "artifact_instances",
        ["conversation_id", "draft_owner_call_id"],
        postgresql_where=sa.text("draft_owner_call_id IS NOT NULL"),
    )
    op.create_index(
        "uq_artifact_instances_draft_revision",
        "artifact_instances",
        ["draft_of_artifact_id", "draft_owner_call_id"],
        unique=True,
        postgresql_where=sa.text("draft_of_artifact_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_artifact_instances_draft_revision", table_name="artifact_instances")
    op.drop_index("idx_artifact_instances_draft_owner", table_name="artifact_instances")
    op.drop_constraint("ck_artifact_instances_draft_shape", "artifact_instances", type_="check")
    op.drop_column("artifact_instances", "draft_base_content_hash")
    op.drop_column("artifact_instances", "draft_of_artifact_id")
    op.drop_column("artifact_instances", "draft_publisher_call_id")
    op.drop_column("artifact_instances", "draft_owner_call_id")
