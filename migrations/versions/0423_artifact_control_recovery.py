"""Invalidate conversation projection controls on independent artifact writes."""

from alembic import op

revision = "0423_artifact_control_recovery"
down_revision = "0422_foreground_step_recovery"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("LOCK TABLE conversations, artifact_instances IN SHARE ROW EXCLUSIVE MODE")
    op.drop_constraint("ck_recovery_change_kind", "conversation_recovery_changes", type_="check")
    op.create_check_constraint(
        "ck_recovery_change_kind",
        "conversation_recovery_changes",
        "entity_kind IN ('part', 'metric', 'run', 'artifact')",
    )
    op.execute("""
        INSERT INTO conversation_recovery_changes(conversation_id,entity_kind,entity_id,writer_xid)
        SELECT conversation_id,'artifact',id,pg_current_xact_id()::text::numeric FROM artifact_instances
    """)
    op.execute("""
        CREATE TRIGGER conversation_recovery_change AFTER INSERT OR UPDATE OR DELETE ON artifact_instances
        FOR EACH ROW EXECUTE FUNCTION record_conversation_recovery_change('artifact')
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE conversations, artifact_instances IN SHARE ROW EXCLUSIVE MODE")
    op.execute("DROP TRIGGER conversation_recovery_change ON artifact_instances")
    op.execute("DELETE FROM conversation_recovery_changes WHERE entity_kind='artifact'")
    op.drop_constraint("ck_recovery_change_kind", "conversation_recovery_changes", type_="check")
    op.create_check_constraint(
        "ck_recovery_change_kind", "conversation_recovery_changes", "entity_kind IN ('part', 'metric', 'run')"
    )
