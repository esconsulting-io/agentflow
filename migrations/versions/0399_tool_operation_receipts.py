"""Retain dispatch evidence without copying tool arguments or returned results."""

from alembic import op

revision = "0399_tool_operation_receipts"
down_revision = "0398_outbox_parked_index"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='5s'")
    op.execute("""
        CREATE TABLE tool_operation_receipts (
            idempotency_key varchar(64) PRIMARY KEY,
            intent_digest varchar(64) NOT NULL,
            attempt_id uuid NOT NULL UNIQUE,
            status text NOT NULL CHECK(status IN ('started','completed','unknown')),
            created_at timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz,
            CHECK ((status = 'started') = (finished_at IS NULL))
        )
    """)
    op.execute("""
        CREATE FUNCTION protect_tool_operation_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Tool operation evidence must be retained' USING ERRCODE='23514';
            END IF;
            IF (to_jsonb(NEW)-ARRAY['status','finished_at']) IS DISTINCT FROM
               (to_jsonb(OLD)-ARRAY['status','finished_at']) OR OLD.status <> 'started' THEN
                RAISE EXCEPTION 'Tool operation intent and terminal evidence are immutable' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER tool_operation_receipt_immutable BEFORE UPDATE OR DELETE ON tool_operation_receipts
        FOR EACH ROW EXECUTE FUNCTION protect_tool_operation_receipt()
    """)


def downgrade() -> None:
    raise RuntimeError("Retain tool operation evidence; removing it can permit repeated external effects")
