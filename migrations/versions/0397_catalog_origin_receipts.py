"""Retain content-free catalog creation provenance independently of its source chat."""

from alembic import op

revision = "0397_catalog_origin_receipts"
down_revision = "0396_part_started_at_utc"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='5s'")
    op.execute("""
        CREATE TABLE catalog_origin_receipts (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            resource_kind varchar(32) NOT NULL,
            resource_id varchar(255) NOT NULL,
            surface varchar(32) NOT NULL CHECK (surface IN ('catalog_api', 'chat_draft')),
            conversation_id varchar(255),
            draft_artifact_id varchar(36),
            source_part_id varchar(255),
            source_call_id varchar(255),
            model_name text,
            model_evidence varchar(32) NOT NULL CHECK (model_evidence IN (
                'unrecorded', 'single_source_call_model', 'multiple_source_call_models'
            )),
            definition_sha256 varchar(64) NOT NULL CHECK (definition_sha256 ~ '^[0-9a-f]{64}$'),
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            CHECK ((surface = 'catalog_api' AND conversation_id IS NULL AND draft_artifact_id IS NULL)
                OR (surface = 'chat_draft' AND conversation_id IS NOT NULL AND draft_artifact_id IS NOT NULL)),
            CHECK ((model_evidence = 'single_source_call_model') = (model_name IS NOT NULL))
        )
    """)
    op.execute(
        "CREATE INDEX catalog_origin_receipts_resource ON catalog_origin_receipts(resource_kind, resource_id, id DESC)"
    )
    op.execute("""
        CREATE FUNCTION protect_catalog_origin_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Catalog origin receipts are immutable' USING ERRCODE='23514';
        END $$
    """)
    op.execute("""
        CREATE TRIGGER catalog_origin_receipt_immutable BEFORE UPDATE ON catalog_origin_receipts
        FOR EACH ROW EXECUTE FUNCTION protect_catalog_origin_receipt()
    """)


def downgrade() -> None:
    # Source deletion or rollback must not erase the evidence that a resource was created.
    pass
