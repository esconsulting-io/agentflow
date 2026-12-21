"""Unify skills/artifacts/knowledge_bases under one resource shape.

- Rename existing ``artifacts`` table → ``artifact_instances`` (the runtime
  per-conversation artifact instances, distinct from the catalog).
- Rename ``artifact_types`` → ``artifacts`` (the catalog).
- Rename ``agent_kbs`` → ``agent_knowledge_bases`` (column ``kb_id`` →
  ``knowledge_base_id``).
- Drop ``target_agents`` columns from ``skills`` and ``artifacts``; agent
  membership lives only in the junction tables now.
- Add lifecycle metadata columns to ``artifacts`` (actions, default_status,
  streaming_status, supports_streaming, display_mode, summarizer_name) so
  framework-shipped artifact behaviour is fully describable from a DB row.
- Switch ``agent_skills`` and ``agent_artifacts`` junctions from name keys
  to UUID FKs into the catalog tables (drop+recreate; no production data).
- Create ``skill_files`` for support files in a skill bundle.

Revision ID: 0025_unify_resources
Revises: 0024_add_skills_and_artifact_types
Create Date: 2026-04-19
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0025_unify_resources"
down_revision = "0024_add_skills_and_artifact_types"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # ------------------------------------------------------------------
    # 1. Rename existing artifacts (runtime instances) → artifact_instances.
    #    Done FIRST so the freed-up "artifacts" name is available for the
    #    catalog table (renamed from artifact_types).
    # ------------------------------------------------------------------
    op.execute("ALTER INDEX IF EXISTS idx_artifacts_conversation RENAME TO idx_artifact_instances_conversation")
    op.execute("ALTER INDEX IF EXISTS idx_artifacts_type RENAME TO idx_artifact_instances_type")
    op.execute("ALTER INDEX IF EXISTS idx_artifacts_created_at RENAME TO idx_artifact_instances_created_at")
    op.rename_table("artifacts", "artifact_instances")

    # ------------------------------------------------------------------
    # 2. Rename artifact_types → artifacts (the catalog).
    # ------------------------------------------------------------------
    op.execute("ALTER INDEX IF EXISTS idx_artifact_types_name RENAME TO idx_artifacts_name")
    op.execute("ALTER INDEX IF EXISTS idx_artifact_types_is_active RENAME TO idx_artifacts_is_active")
    op.execute("ALTER INDEX IF EXISTS idx_artifact_types_created_at RENAME TO idx_artifacts_created_at")
    op.execute("ALTER INDEX IF EXISTS idx_artifact_types_created_by RENAME TO idx_artifacts_created_by")
    op.rename_table("artifact_types", "artifacts")

    # ------------------------------------------------------------------
    # 3. Add lifecycle metadata columns to the artifacts catalog so
    #    framework artifact behaviour is fully describable from a DB row.
    # ------------------------------------------------------------------
    op.add_column("artifacts", sa.Column("default_status", sa.String(64), nullable=False, server_default="Draft"))
    op.add_column("artifacts", sa.Column("streaming_status", sa.String(64), nullable=False, server_default=""))
    op.add_column("artifacts", sa.Column("actions", postgresql.JSONB(), nullable=False, server_default="{}"))
    op.add_column(
        "artifacts",
        sa.Column("supports_streaming", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.add_column("artifacts", sa.Column("display_mode", sa.String(32), nullable=False, server_default="panel"))
    op.add_column("artifacts", sa.Column("summarizer_name", sa.String(64), nullable=True))

    # ------------------------------------------------------------------
    # 4. Drop target_agents from skills + artifacts. Agent membership lives
    #    only in the junction tables now.
    # ------------------------------------------------------------------
    op.drop_column("skills", "target_agents")
    op.drop_column("artifacts", "target_agents")

    # ------------------------------------------------------------------
    # 5. Switch agent_skills + agent_artifacts to UUID FKs.
    #    Drop+recreate is safe — no production data exists in these
    #    junctions yet (introduced in 0021/0022 in the same dev cycle).
    # ------------------------------------------------------------------
    op.drop_index("idx_agent_skills_active", table_name="agent_skills", if_exists=True)
    op.drop_index("idx_agent_skills_agent", table_name="agent_skills", if_exists=True)
    op.drop_table("agent_skills")
    op.create_table(
        "agent_skills",
        sa.Column(
            "agent_id",
            sa.String(255),
            sa.ForeignKey("agents.agent_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "skill_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("skills.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("config", postgresql.JSONB(), server_default="{}", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_agent_skills_agent", "agent_skills", ["agent_id"])
    op.create_index("idx_agent_skills_skill", "agent_skills", ["skill_id"])
    op.create_index("idx_agent_skills_active", "agent_skills", ["is_active"])

    op.drop_index("idx_agent_artifacts_active", table_name="agent_artifacts", if_exists=True)
    op.drop_index("idx_agent_artifacts_agent", table_name="agent_artifacts", if_exists=True)
    op.drop_table("agent_artifacts")
    op.create_table(
        "agent_artifacts",
        sa.Column(
            "agent_id",
            sa.String(255),
            sa.ForeignKey("agents.agent_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "artifact_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("artifacts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("config", postgresql.JSONB(), server_default="{}", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_agent_artifacts_agent", "agent_artifacts", ["agent_id"])
    op.create_index("idx_agent_artifacts_artifact", "agent_artifacts", ["artifact_id"])
    op.create_index("idx_agent_artifacts_active", "agent_artifacts", ["is_active"])

    # ------------------------------------------------------------------
    # 6. Rename agent_kbs → agent_knowledge_bases (column kb_id →
    #    knowledge_base_id) for naming parity.
    # ------------------------------------------------------------------
    op.execute("ALTER INDEX IF EXISTS idx_agent_kbs_agent RENAME TO idx_agent_knowledge_bases_agent")
    op.execute("ALTER INDEX IF EXISTS idx_agent_kbs_kb RENAME TO idx_agent_knowledge_bases_kb")
    op.execute("ALTER INDEX IF EXISTS idx_agent_kbs_active RENAME TO idx_agent_knowledge_bases_active")
    op.alter_column("agent_kbs", "kb_id", new_column_name="knowledge_base_id")
    op.rename_table("agent_kbs", "agent_knowledge_bases")

    # ------------------------------------------------------------------
    # 7. Skill bundle support files.
    # ------------------------------------------------------------------
    op.create_table(
        "skill_files",
        sa.Column(
            "skill_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("skills.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("path", sa.String(500), primary_key=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_skill_files_skill", "skill_files", ["skill_id"])


def downgrade() -> None:
    # Skill files
    op.drop_index("idx_skill_files_skill", table_name="skill_files")
    op.drop_table("skill_files")

    # agent_knowledge_bases → agent_kbs
    op.rename_table("agent_knowledge_bases", "agent_kbs")
    op.alter_column("agent_kbs", "knowledge_base_id", new_column_name="kb_id")
    op.execute("ALTER INDEX IF EXISTS idx_agent_knowledge_bases_active RENAME TO idx_agent_kbs_active")
    op.execute("ALTER INDEX IF EXISTS idx_agent_knowledge_bases_kb RENAME TO idx_agent_kbs_kb")
    op.execute("ALTER INDEX IF EXISTS idx_agent_knowledge_bases_agent RENAME TO idx_agent_kbs_agent")

    # Junctions → name-keyed
    op.drop_index("idx_agent_artifacts_active", table_name="agent_artifacts")
    op.drop_index("idx_agent_artifacts_artifact", table_name="agent_artifacts")
    op.drop_index("idx_agent_artifacts_agent", table_name="agent_artifacts")
    op.drop_table("agent_artifacts")
    op.create_table(
        "agent_artifacts",
        sa.Column(
            "agent_id",
            sa.String(255),
            sa.ForeignKey("agents.agent_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("artifact_name", sa.String(64), primary_key=True),
        sa.Column("config", postgresql.JSONB(), server_default="{}", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_agent_artifacts_agent", "agent_artifacts", ["agent_id"])
    op.create_index("idx_agent_artifacts_active", "agent_artifacts", ["is_active"])

    op.drop_index("idx_agent_skills_active", table_name="agent_skills")
    op.drop_index("idx_agent_skills_skill", table_name="agent_skills")
    op.drop_index("idx_agent_skills_agent", table_name="agent_skills")
    op.drop_table("agent_skills")
    op.create_table(
        "agent_skills",
        sa.Column(
            "agent_id",
            sa.String(255),
            sa.ForeignKey("agents.agent_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("skill_name", sa.String(64), primary_key=True),
        sa.Column("config", postgresql.JSONB(), server_default="{}", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("idx_agent_skills_agent", "agent_skills", ["agent_id"])
    op.create_index("idx_agent_skills_active", "agent_skills", ["is_active"])

    # Restore target_agents
    op.add_column(
        "artifacts",
        sa.Column("target_agents", postgresql.JSONB(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "skills",
        sa.Column("target_agents", postgresql.JSONB(), nullable=False, server_default="[]"),
    )

    # Drop lifecycle columns from artifacts
    op.drop_column("artifacts", "summarizer_name")
    op.drop_column("artifacts", "display_mode")
    op.drop_column("artifacts", "supports_streaming")
    op.drop_column("artifacts", "actions")
    op.drop_column("artifacts", "streaming_status")
    op.drop_column("artifacts", "default_status")

    # Catalog rename back
    op.rename_table("artifacts", "artifact_types")
    op.execute("ALTER INDEX IF EXISTS idx_artifacts_created_by RENAME TO idx_artifact_types_created_by")
    op.execute("ALTER INDEX IF EXISTS idx_artifacts_created_at RENAME TO idx_artifact_types_created_at")
    op.execute("ALTER INDEX IF EXISTS idx_artifacts_is_active RENAME TO idx_artifact_types_is_active")
    op.execute("ALTER INDEX IF EXISTS idx_artifacts_name RENAME TO idx_artifact_types_name")

    # Instances rename back
    op.rename_table("artifact_instances", "artifacts")
    op.execute("ALTER INDEX IF EXISTS idx_artifact_instances_created_at RENAME TO idx_artifacts_created_at")
    op.execute("ALTER INDEX IF EXISTS idx_artifact_instances_type RENAME TO idx_artifacts_type")
    op.execute("ALTER INDEX IF EXISTS idx_artifact_instances_conversation RENAME TO idx_artifacts_conversation")
