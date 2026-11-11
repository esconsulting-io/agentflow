"""Tenant overlays for skills and artifact types — DB rows that augment the
filesystem-resident framework defaults.

Revision ID: 0024_add_skills_and_artifact_types
Revises: 0023_drop_enable_retrieval
Create Date: 2026-04-19
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0024_add_skills_and_artifact_types"
down_revision = "0023_drop_enable_retrieval"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # Alembic's default alembic_version.version_num is VARCHAR(32). Our
    # revision IDs from 0024 onward exceed that ("0024_add_skills_and_artifact_types"
    # is 34 chars). Widen once here so future revisions never trip the limit.
    op.execute("ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(255)")

    op.create_table(
        "skills",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(64), nullable=False, unique=True),
        sa.Column("description", sa.String(1024), nullable=False),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("target_agents", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("created_by_user_id", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.create_index("idx_skills_name", "skills", ["name"], unique=True)
    op.create_index("idx_skills_is_active", "skills", ["is_active"])
    op.create_index("idx_skills_created_at", "skills", ["created_at"])
    op.create_index("idx_skills_created_by", "skills", ["created_by_user_id"])

    op.create_table(
        "artifact_types",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(64), nullable=False, unique=True),
        sa.Column("description", sa.String(1024), nullable=False),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("label", sa.String(255), nullable=False),
        sa.Column("icon", sa.String(100), nullable=False, server_default="sparkles"),
        sa.Column("target_agents", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("created_by_user_id", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.create_index("idx_artifact_types_name", "artifact_types", ["name"], unique=True)
    op.create_index("idx_artifact_types_is_active", "artifact_types", ["is_active"])
    op.create_index("idx_artifact_types_created_at", "artifact_types", ["created_at"])
    op.create_index("idx_artifact_types_created_by", "artifact_types", ["created_by_user_id"])


def downgrade() -> None:
    for idx in (
        "idx_artifact_types_created_by",
        "idx_artifact_types_created_at",
        "idx_artifact_types_is_active",
        "idx_artifact_types_name",
    ):
        op.drop_index(idx, table_name="artifact_types")
    op.drop_table("artifact_types")
    for idx in (
        "idx_skills_created_by",
        "idx_skills_created_at",
        "idx_skills_is_active",
        "idx_skills_name",
    ):
        op.drop_index(idx, table_name="skills")
    op.drop_table("skills")
