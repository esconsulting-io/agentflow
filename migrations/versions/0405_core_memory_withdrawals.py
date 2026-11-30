"""Invalidate future frozen prompts when an existing core fact is withdrawn."""

from alembic import op
import sqlalchemy as sa

revision = "0405_core_memory_withdrawals"
down_revision = "0404_kb_object_deletion_receipts"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "core_memory_withdrawals",
        sa.Column("scope_key", sa.LargeBinary(), primary_key=True),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default=sa.text("1")),
        sa.CheckConstraint("octet_length(scope_key) = 32", name="core_memory_withdrawal_key"),
        sa.CheckConstraint("revision > 0", name="core_memory_withdrawal_revision"),
    )
    op.execute("""
    CREATE FUNCTION core_memory_scope_key(text, text, text, text) RETURNS bytea
    LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
        SELECT sha256(convert_to(jsonb_build_array($1, $2, $3, $4)::text, 'UTF8'))
    $$
    """)
    op.execute("""
    CREATE FUNCTION record_core_memory_withdrawal() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF OLD.kind = 'core' THEN
            IF TG_OP = 'UPDATE' THEN
                IF ROW(OLD.content, OLD.kind, OLD.owner_user_id, OLD.scope_partition_key, OLD.scope,
                       OLD.agent_id, OLD.valid_until) IS NOT DISTINCT FROM
                   ROW(NEW.content, NEW.kind, NEW.owner_user_id, NEW.scope_partition_key, NEW.scope,
                       NEW.agent_id, NEW.valid_until) THEN
                    RETURN NULL;
                END IF;
            END IF;
            INSERT INTO core_memory_withdrawals(scope_key, revision)
            VALUES (core_memory_scope_key(OLD.owner_user_id, OLD.scope_partition_key, OLD.scope, OLD.agent_id), 1)
            ON CONFLICT (scope_key) DO UPDATE SET revision = core_memory_withdrawals.revision + 1;
        END IF;
        RETURN NULL;
    END $$
    """)
    op.execute("""
    CREATE TRIGGER core_memory_withdrawal AFTER UPDATE OR DELETE ON memories
    FOR EACH ROW EXECUTE FUNCTION record_core_memory_withdrawal()
    """)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT 1 FROM core_memory_withdrawals)")):
        raise RuntimeError("Retain core memory withdrawal evidence; populated downgrade is unsafe")
    op.execute("DROP TRIGGER core_memory_withdrawal ON memories")
    op.execute("DROP FUNCTION record_core_memory_withdrawal()")
    op.execute("DROP FUNCTION core_memory_scope_key(text, text, text, text)")
    op.drop_table("core_memory_withdrawals")
