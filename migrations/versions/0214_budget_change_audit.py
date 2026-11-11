"""Add ordinary tenant-local administrative budget evidence; no history backfill.

Revision ID: 0214_budget_change_audit
Revises: 0213_byo_pricing_authorization

An additive empty table permits old writers during a rolling deploy. Audit
coverage starts when the new writers run; historical actor/reason evidence is
not fabricated. No partition, startup job, or accounting activation is added.
"""

from alembic import op

revision = "0214_budget_change_audit"
down_revision = "0213_byo_pricing_authorization"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("""
        CREATE TABLE budget_change_audit (
            id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            tenant_name TEXT NOT NULL,
            resource_type TEXT NOT NULL,
            resource_id TEXT NOT NULL,
            actor_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            old_value JSONB NOT NULL,
            new_value JSONB NOT NULL,
            effective_from TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            CHECK (jsonb_typeof(old_value) IN ('object', 'null')),
            CHECK (jsonb_typeof(new_value) IN ('object', 'null'))
        )
    """)
    op.execute("""
        CREATE INDEX ix_budget_change_audit_resource
        ON budget_change_audit (resource_type, resource_id, id DESC)
    """)
    op.execute("""
        CREATE FUNCTION reject_budget_change_audit_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Budget change audit is append-only';
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER budget_change_audit_immutable
        BEFORE UPDATE OR DELETE ON budget_change_audit
        FOR EACH ROW EXECUTE FUNCTION reject_budget_change_audit_mutation()
    """)


def downgrade() -> None:
    # Keep genuine administrative evidence across application rollback.
    pass
