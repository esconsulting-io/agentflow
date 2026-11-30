"""Track independent immutable trace-link changes in the existing recovery index."""

from alembic import op

revision = "0417_recovery_trace_changes"
down_revision = "0416_lab_source_changes"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION record_trace_recovery_change() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE target_id text;
        BEGIN
            IF TG_OP = 'UPDATE' AND
               ROW(NEW.part_id, NEW.content_hash) IS NOT DISTINCT FROM ROW(OLD.part_id, OLD.content_hash) THEN
                RETURN NULL;
            END IF;
            IF TG_OP = 'DELETE' THEN target_id := OLD.part_id; ELSE target_id := NEW.part_id; END IF;
            INSERT INTO conversation_recovery_changes(conversation_id, entity_kind, entity_id, writer_xid)
            SELECT p.conversation_id, 'part', p.id, pg_current_xact_id()::text::numeric
            FROM conversation_parts p WHERE p.id = target_id
            ON CONFLICT (conversation_id, entity_kind, entity_id) DO UPDATE SET writer_xid = EXCLUDED.writer_xid;
            IF TG_OP = 'UPDATE' AND OLD.part_id IS DISTINCT FROM NEW.part_id THEN
                INSERT INTO conversation_recovery_changes(conversation_id, entity_kind, entity_id, writer_xid)
                SELECT p.conversation_id, 'part', p.id, pg_current_xact_id()::text::numeric
                FROM conversation_parts p WHERE p.id = OLD.part_id
                ON CONFLICT (conversation_id, entity_kind, entity_id) DO UPDATE SET writer_xid = EXCLUDED.writer_xid;
            END IF;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER trace_recovery_change AFTER INSERT OR UPDATE OR DELETE ON agent_lab_trace_phase_payloads
        FOR EACH ROW EXECUTE FUNCTION record_trace_recovery_change()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER trace_recovery_change ON agent_lab_trace_phase_payloads")
    op.execute("DROP FUNCTION record_trace_recovery_change()")
