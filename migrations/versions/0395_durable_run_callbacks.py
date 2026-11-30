"""Persist callback destinations and commit delivery with the terminal run CAS."""

from alembic import op

revision = "0395_durable_run_callbacks"
down_revision = "0394_funder_receipt_retention"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='5s'")
    op.execute("""
        CREATE TABLE conversation_run_callbacks (
            run_id varchar(255) PRIMARY KEY REFERENCES conversation_runs(id) ON DELETE CASCADE,
            callback_url text NOT NULL CHECK(length(callback_url)>0),
            secret_enc text NOT NULL CHECK(length(secret_enc)>0),
            outbox_id uuid UNIQUE,
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE FUNCTION protect_run_callback_destination() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF (to_jsonb(NEW)-'outbox_id') IS DISTINCT FROM (to_jsonb(OLD)-'outbox_id')
               OR (OLD.outbox_id IS NOT NULL AND NEW.outbox_id IS DISTINCT FROM OLD.outbox_id) THEN
                RAISE EXCEPTION 'A run callback destination and queued identity are immutable' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER conversation_run_callback_immutable BEFORE UPDATE ON conversation_run_callbacks
        FOR EACH ROW EXECUTE FUNCTION protect_run_callback_destination()
    """)
    op.execute("""
        CREATE FUNCTION enqueue_terminal_run_callback() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE callback conversation_run_callbacks%ROWTYPE; delivery uuid;
        BEGIN
            SELECT * INTO callback FROM conversation_run_callbacks WHERE run_id=NEW.id FOR UPDATE;
            IF NOT FOUND OR callback.outbox_id IS NOT NULL THEN RETURN NULL; END IF;
            IF NEW.message_id IS NULL OR length(NEW.message_id)=0 THEN
                RAISE EXCEPTION 'A callback requires a correlated message_id' USING ERRCODE='23514';
            END IF;
            delivery := gen_random_uuid();
            INSERT INTO persistence_outbox(id,handler,payload) VALUES(delivery,'deliver_run_callback',
                jsonb_build_object('callback_url',callback.callback_url,'callback_secret_enc',callback.secret_enc,
                    'body',jsonb_build_object('run_id',NEW.id,'conversation_id',NEW.conversation_id,
                                             'message_id',NEW.message_id,'run_status',NEW.status)));
            UPDATE conversation_run_callbacks SET outbox_id=delivery WHERE run_id=NEW.id;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER conversation_run_terminal_callback AFTER UPDATE OF status ON conversation_runs
        FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status AND NEW.status IN ('completed','failed','cancelled'))
        EXECUTE FUNCTION enqueue_terminal_run_callback()
    """)


def downgrade() -> None:
    raise RuntimeError("Drain registered callbacks and retain encrypted destinations before downgrading")
