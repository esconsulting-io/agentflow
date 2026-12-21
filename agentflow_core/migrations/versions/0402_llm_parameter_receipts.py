"""Retain content-free effective sampling parameters beyond diagnostic snapshot expiry."""

from alembic import op

revision = "0402_llm_parameter_receipts"
down_revision = "0401_frozen_prompt_provenance"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='5s'")
    op.execute("""
        CREATE TABLE llm_parameter_receipts (
            usage_event_key text PRIMARY KEY,
            conversation_id varchar(255) NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
            call_id text NOT NULL,
            model_id varchar(255) NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            temperature double precision CHECK (temperature BETWEEN 0 AND 2),
            max_tokens integer CHECK (max_tokens > 0),
            top_p double precision CHECK (top_p BETWEEN 0 AND 1),
            frequency_penalty double precision CHECK (frequency_penalty BETWEEN -2 AND 2),
            presence_penalty double precision CHECK (presence_penalty BETWEEN -2 AND 2),
            response_format_type varchar(16) CHECK (response_format_type IN ('text','json_object','json_schema')),
            response_format_sha256 char(64),
            CHECK ((response_format_type IS NULL) = (response_format_sha256 IS NULL))
        )
    """)
    op.execute(
        "CREATE INDEX llm_parameter_receipts_conversation_call ON llm_parameter_receipts(conversation_id,call_id)"
    )
    op.execute("""
        CREATE FUNCTION guard_llm_parameter_receipt_update() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'LLM parameter receipts are immutable'; END $$
    """)
    op.execute("""
        CREATE TRIGGER llm_parameter_receipts_immutable BEFORE UPDATE ON llm_parameter_receipts
        FOR EACH ROW EXECUTE FUNCTION guard_llm_parameter_receipt_update()
    """)


def downgrade() -> None:
    op.execute("DROP TABLE llm_parameter_receipts")
    op.execute("DROP FUNCTION guard_llm_parameter_receipt_update()")
