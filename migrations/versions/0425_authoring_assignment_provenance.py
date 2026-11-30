"""Distinguish new managed skill grants without inferring historical tenant intent."""

from alembic import op

revision = "0425_authoring_assignment_provenance"
down_revision = "0424_conversation_run_recovery_index"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='5s'")
    # The constant default is metadata-only. Historical and old-writer selections retain user ownership.
    op.execute("ALTER TABLE agent_skills ADD COLUMN assignment_source varchar(32) NOT NULL DEFAULT 'user'")
    op.create_check_constraint(
        "check_agent_skills_assignment_source", "agent_skills", "assignment_source IN ('system_default', 'user')"
    )


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS(SELECT FROM agent_skills WHERE assignment_source='system_default') THEN
            RAISE EXCEPTION 'Managed skill provenance prevents downgrade';
        END IF;
    END $$""")
    op.drop_constraint("check_agent_skills_assignment_source", "agent_skills", type_="check")
    op.drop_column("agent_skills", "assignment_source")
