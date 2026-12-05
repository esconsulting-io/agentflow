"""Retire the artifact-only agent and MainAgent's managed authoring grants."""

from alembic import op

revision = "0453_resource_author"
down_revision = "0452_prompt_composition"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='5s'")
    # Preserve old agent identities and conversation history. Bootstrap seeds the replacement and its parent link.
    op.execute("UPDATE agents SET is_active=false WHERE name='ArtifactAuthorAgent' AND is_system_agent")
    for table, resource_table, column, names in (
        ("agent_skills", "skills", "skill_id", "'skill-authoring','tool-authoring','artifact-authoring'"),
        ("agent_artifacts", "artifacts", "artifact_id", "'draft_skill','draft_tool','draft_artifact_renderer'"),
    ):
        op.execute(f"""UPDATE {table} SET is_active=false
            WHERE assignment_source='system_default'
            AND agent_id IN (SELECT id FROM agents WHERE name='MainAgent' AND is_system_agent)
            AND {column} IN (SELECT id FROM {resource_table} WHERE name IN ({names}))""")


def downgrade() -> None:
    raise RuntimeError("Resource author replacement requires a forward migration; do not restore obsolete grants.")
