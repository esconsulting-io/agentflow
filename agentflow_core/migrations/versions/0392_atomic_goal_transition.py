"""Track the durable transcript projection of each goal."""

from alembic import op

revision = "0392_atomic_goal_transition"
down_revision = "0391_conversation_wake_budget"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '5min'")
    op.execute("""
        ALTER TABLE goal_runs ADD COLUMN transition_event_part_id varchar(255)
            REFERENCES conversation_parts(id) ON DELETE SET NULL
    """)
    op.execute("""
        CREATE INDEX idx_goal_transition_pending ON goal_runs(created_at,id)
        WHERE transition_event_part_id IS NULL
    """)
    op.execute("""
        CREATE FUNCTION invalidate_goal_transition_projection() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            UPDATE goal_runs SET transition_event_part_id=NULL WHERE id=NEW.goal_id;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER goal_event_invalidates_transition_projection AFTER INSERT ON goal_events
        FOR EACH ROW EXECUTE FUNCTION invalidate_goal_transition_projection()
    """)
    op.execute("""
        CREATE UNIQUE INDEX idx_goal_transition_part ON goal_runs(transition_event_part_id)
        WHERE transition_event_part_id IS NOT NULL
    """)
    op.execute("""
        CREATE FUNCTION protect_goal_transition_projection() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.extra_metadata->>'trigger_type'='goal_transition'
                AND (NEW.content IS DISTINCT FROM OLD.content
                    OR NEW.extra_metadata IS DISTINCT FROM OLD.extra_metadata
                    OR NEW.seq IS DISTINCT FROM OLD.seq
                    OR NEW.part_type IS DISTINCT FROM OLD.part_type
                    OR NEW.conversation_id IS DISTINCT FROM OLD.conversation_id)
                AND EXISTS(SELECT 1 FROM goal_runs WHERE transition_event_part_id=OLD.id)
            THEN
                RAISE EXCEPTION 'Certified goal transition cannot be overwritten' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER protect_certified_goal_transition BEFORE UPDATE ON conversation_parts
        FOR EACH ROW EXECUTE FUNCTION protect_goal_transition_projection()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER protect_certified_goal_transition ON conversation_parts")
    op.execute("DROP FUNCTION protect_goal_transition_projection()")
    op.execute("DROP INDEX idx_goal_transition_part")
    op.execute("DROP TRIGGER goal_event_invalidates_transition_projection ON goal_events")
    op.execute("DROP FUNCTION invalidate_goal_transition_projection()")
    op.execute("DROP INDEX idx_goal_transition_pending")
    op.execute("ALTER TABLE goal_runs DROP COLUMN transition_event_part_id")
