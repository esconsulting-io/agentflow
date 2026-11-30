"""Track latest durable recovery changes without serializing all conversation writers."""

from alembic import op
import sqlalchemy as sa

revision = "0409_conversation_recovery_changes"
down_revision = "0408_artifact_definition_versions"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    # Populate under writer exclusion: every existing identity must exist before its first
    # UPDATE so the trigger's conflict update does not acquire a new parent FK lock.
    op.execute("LOCK TABLE conversations, conversation_parts, execution_metrics IN SHARE ROW EXCLUSIVE MODE")
    op.create_table(
        "conversation_recovery_changes",
        sa.Column(
            "conversation_id", sa.String(255), sa.ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("entity_kind", sa.String(10), primary_key=True),
        sa.Column("entity_id", sa.String(255), primary_key=True),
        sa.Column("writer_xid", sa.Numeric(20, 0), nullable=False),
        sa.CheckConstraint("entity_kind IN ('part', 'metric')", name="ck_recovery_change_kind"),
        sa.CheckConstraint("writer_xid BETWEEN 0 AND 18446744073709551615", name="ck_recovery_change_xid"),
    )
    op.create_index(
        "ix_recovery_changes_writer",
        "conversation_recovery_changes",
        ["conversation_id", "writer_xid", "entity_kind", "entity_id"],
    )
    op.execute("""
        INSERT INTO conversation_recovery_changes
        SELECT conversation_id, 'part', id, pg_current_xact_id()::text::numeric FROM conversation_parts
        UNION ALL
        SELECT conversation_id, 'metric', id, pg_current_xact_id()::text::numeric FROM execution_metrics
        WHERE conversation_id IS NOT NULL
    """)
    op.execute("""
        CREATE FUNCTION record_conversation_recovery_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                INSERT INTO conversation_recovery_changes(conversation_id, entity_kind, entity_id, writer_xid)
                SELECT OLD.conversation_id, TG_ARGV[0], OLD.id, pg_current_xact_id()::text::numeric
                WHERE EXISTS (SELECT 1 FROM conversations WHERE id = OLD.conversation_id)
                ON CONFLICT (conversation_id, entity_kind, entity_id)
                DO UPDATE SET writer_xid = EXCLUDED.writer_xid;
            END IF;
            IF TG_OP <> 'DELETE' THEN
                IF TG_OP = 'INSERT' OR
                   ROW(NEW.conversation_id, NEW.id) IS DISTINCT FROM ROW(OLD.conversation_id, OLD.id) THEN
                    INSERT INTO conversation_recovery_changes(conversation_id, entity_kind, entity_id, writer_xid)
                    SELECT NEW.conversation_id, TG_ARGV[0], NEW.id, pg_current_xact_id()::text::numeric
                    WHERE EXISTS (SELECT 1 FROM conversations WHERE id = NEW.conversation_id)
                    ON CONFLICT (conversation_id, entity_kind, entity_id)
                    DO UPDATE SET writer_xid = EXCLUDED.writer_xid;
                END IF;
            END IF;
            RETURN NULL;
        END $$
    """)
    for table, kind in (("conversation_parts", "part"), ("execution_metrics", "metric")):
        op.execute(f"""
            CREATE TRIGGER conversation_recovery_change AFTER INSERT OR UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION record_conversation_recovery_change('{kind}')
        """)


def downgrade() -> None:
    op.execute("DROP TRIGGER conversation_recovery_change ON execution_metrics")
    op.execute("DROP TRIGGER conversation_recovery_change ON conversation_parts")
    op.execute("DROP FUNCTION record_conversation_recovery_change()")
    op.drop_table("conversation_recovery_changes")
