"""Track run lifecycle changes for bounded historical recovery reads."""

from alembic import op

revision = "0421_conversation_run_recovery_changes"
down_revision = "0420_kb_text_search_configuration"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    # Seed every existing identity before allowing updates, avoiding a first-write
    # parent FK lock just as the original part/metric recovery migration does.
    op.execute("LOCK TABLE conversations, conversation_runs IN SHARE ROW EXCLUSIVE MODE")
    op.drop_constraint("ck_recovery_change_kind", "conversation_recovery_changes", type_="check")
    op.create_check_constraint(
        "ck_recovery_change_kind", "conversation_recovery_changes", "entity_kind IN ('part', 'metric', 'run')"
    )
    op.execute("""
        INSERT INTO conversation_recovery_changes(conversation_id,entity_kind,entity_id,writer_xid)
        SELECT conversation_id,'run',id,pg_current_xact_id()::text::numeric FROM conversation_runs
    """)
    op.execute("""
        CREATE TRIGGER conversation_recovery_change AFTER INSERT OR UPDATE OR DELETE ON conversation_runs
        FOR EACH ROW EXECUTE FUNCTION record_conversation_recovery_change('run')
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE conversations, conversation_runs IN SHARE ROW EXCLUSIVE MODE")
    op.execute("DROP TRIGGER conversation_recovery_change ON conversation_runs")
    op.execute("DELETE FROM conversation_recovery_changes WHERE entity_kind='run'")
    op.drop_constraint("ck_recovery_change_kind", "conversation_recovery_changes", type_="check")
    op.create_check_constraint(
        "ck_recovery_change_kind", "conversation_recovery_changes", "entity_kind IN ('part', 'metric')"
    )
