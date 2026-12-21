"""Retain accepted evaluation request identities independently of deletable batch jobs."""

from alembic import op
from sqlalchemy import text

revision = "0419_eval_request_receipts"
down_revision = "0418_member_journal_retention"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='5s'")
    op.execute("""CREATE TABLE IF NOT EXISTS evaluation_request_receipts (
        tenant_id varchar(255) NOT NULL,
        owner_user_id varchar(255) NOT NULL,
        idempotency_key varchar(128) NOT NULL,
        request_fingerprint varchar(64),
        cancel_requested boolean NOT NULL DEFAULT false,
        run_id varchar(255) REFERENCES evaluation_runs(id) ON DELETE SET NULL,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (tenant_id,owner_user_id,idempotency_key),
        CONSTRAINT ck_eval_request_key CHECK (length(idempotency_key)>0 AND idempotency_key=btrim(idempotency_key)),
        CONSTRAINT ck_eval_request_tenant CHECK (length(tenant_id)>0),
        CONSTRAINT ck_eval_request_fingerprint CHECK (
            (request_fingerprint IS NOT NULL AND request_fingerprint ~ '^[0-9a-f]{64}$')
            OR (request_fingerprint IS NULL AND cancel_requested AND run_id IS NULL)),
        CONSTRAINT uq_eval_request_run UNIQUE (run_id)
    )""")
    op.execute("""CREATE OR REPLACE FUNCTION retain_evaluation_request(
        p_tenant text,p_owner text,p_key text,p_fingerprint text,p_run text
    ) RETURNS void LANGUAGE plpgsql AS $$
    DECLARE retained evaluation_request_receipts%ROWTYPE;
    BEGIN
        IF p_tenant IS NULL OR p_tenant='' OR p_owner IS NULL OR p_owner='' OR p_key IS NULL
           OR p_fingerprint IS NULL OR p_run IS NULL THEN
            RAISE EXCEPTION 'Accepted evaluation request evidence is incomplete' USING ERRCODE='23514';
        END IF;
        IF NOT EXISTS(SELECT FROM evaluation_runs WHERE id=p_run AND owner_user_id=p_owner) THEN
            RAISE EXCEPTION 'Accepted evaluation request owner does not match its run' USING ERRCODE='23514';
        END IF;
        INSERT INTO evaluation_request_receipts(tenant_id,owner_user_id,idempotency_key,request_fingerprint,run_id)
            VALUES(p_tenant,p_owner,p_key,p_fingerprint,p_run) ON CONFLICT DO NOTHING;
        SELECT * INTO retained FROM evaluation_request_receipts
            WHERE tenant_id=p_tenant AND owner_user_id=p_owner AND idempotency_key=p_key;
        IF NOT FOUND OR retained.run_id IS DISTINCT FROM p_run
           OR retained.request_fingerprint IS DISTINCT FROM p_fingerprint THEN
            RAISE EXCEPTION 'Accepted evaluation request conflicts with retained evidence' USING ERRCODE='23514';
        END IF;
    END $$""")
    op.execute("""CREATE OR REPLACE FUNCTION capture_evaluation_request() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.metadata->>'idempotency_key' LIKE 'evaluation:create:%' THEN
            PERFORM retain_evaluation_request(
                NEW.metadata->>'tenant_id', NEW.created_by_user_id,
                substr(NEW.metadata->>'idempotency_key',19),
                NEW.metadata->'config'->>'request_fingerprint', NEW.metadata->'config'->>'run_id');
        END IF;
        RETURN NEW;
    END $$""")
    op.execute("DROP TRIGGER IF EXISTS evaluation_request_capture ON batch_jobs")
    op.execute("""CREATE TRIGGER evaluation_request_capture AFTER INSERT OR UPDATE OF metadata ON batch_jobs
        FOR EACH ROW EXECUTE FUNCTION capture_evaluation_request()""")
    op.execute("""CREATE OR REPLACE FUNCTION protect_evaluation_request() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF TG_OP='DELETE' THEN
            RAISE EXCEPTION 'Accepted evaluation request receipts cannot be deleted' USING ERRCODE='23514';
        END IF;
        IF (NEW.tenant_id,NEW.owner_user_id,NEW.idempotency_key,NEW.request_fingerprint,NEW.created_at)
           IS DISTINCT FROM (OLD.tenant_id,OLD.owner_user_id,OLD.idempotency_key,OLD.request_fingerprint,OLD.created_at)
           OR OLD.cancel_requested AND NOT NEW.cancel_requested
           OR NEW.run_id IS DISTINCT FROM OLD.run_id AND NOT (
               OLD.run_id IS NOT NULL AND NEW.run_id IS NULL
               AND NOT EXISTS(SELECT FROM evaluation_runs WHERE id=OLD.run_id)) THEN
            RAISE EXCEPTION 'Accepted evaluation request receipts are immutable' USING ERRCODE='23514';
        END IF;
        RETURN NEW;
    END $$""")
    op.execute("DROP TRIGGER IF EXISTS evaluation_request_immutable ON evaluation_request_receipts")
    op.execute("""CREATE TRIGGER evaluation_request_immutable BEFORE UPDATE OR DELETE ON evaluation_request_receipts
        FOR EACH ROW EXECUTE FUNCTION protect_evaluation_request()""")

    # Commit the additive capture seam first, then release all source/FK locks after every indexed page.
    # Each page is idempotent, so a timeout or a conflicting historical request can be repaired and resumed.
    with op.get_context().autocommit_block():
        connection = op.get_bind()
        cursor = ""
        while True:
            upper = connection.execute(
                text("SELECT max(id) FROM (SELECT id FROM batch_jobs WHERE id>:cursor ORDER BY id LIMIT 512) page"),
                {"cursor": cursor},
            ).scalar_one()
            if upper is None:
                break
            connection.execute(
                text("""SELECT retain_evaluation_request(
                    metadata->>'tenant_id',created_by_user_id,substr(metadata->>'idempotency_key',19),
                    metadata->'config'->>'request_fingerprint',metadata->'config'->>'run_id')
                    FROM batch_jobs WHERE id>:cursor AND id<=:upper
                    AND metadata->>'idempotency_key' LIKE 'evaluation:create:%'"""),
                {"cursor": cursor, "upper": upper},
            )
            cursor = upper


def downgrade() -> None:
    op.execute("""DO $$ BEGIN
        IF EXISTS(SELECT FROM evaluation_request_receipts) THEN
            RAISE EXCEPTION 'Retained evaluation request receipts prevent downgrade';
        END IF;
    END $$""")
    op.execute("DROP TRIGGER evaluation_request_capture ON batch_jobs")
    op.execute("DROP FUNCTION capture_evaluation_request()")
    op.execute("DROP FUNCTION protect_evaluation_request() CASCADE")
    op.execute("DROP FUNCTION retain_evaluation_request(text,text,text,text,text)")
    op.execute("DROP TABLE evaluation_request_receipts")
