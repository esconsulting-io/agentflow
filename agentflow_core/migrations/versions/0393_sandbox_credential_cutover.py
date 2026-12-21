"""Version and retire legacy raw sandbox credentials per tenant without changing saved source."""

from alembic import op

revision = "0393_sandbox_credential_cutover"
down_revision = "0392_atomic_goal_transition"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("LOCK TABLE tools IN SHARE ROW EXCLUSIVE MODE")
    op.execute("""CREATE TABLE sandbox_credential_policy (
        singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
        catalog_revision bigint NOT NULL DEFAULT 1 CHECK (catalog_revision > 0),
        retired_at timestamptz, retirement_catalog_revision bigint,
        inventory_sha256 varchar(64), review_sha256 varchar(64), proof_sha256 varchar(64),
        reviewed_by_sha256 varchar(64), change_id_sha256 varchar(64), runtime_rollout_sha256 varchar(64),
        CHECK ((retired_at IS NULL) = (inventory_sha256 IS NULL))
    )""")
    op.execute("INSERT INTO sandbox_credential_policy(singleton) VALUES (true)")
    op.execute("""CREATE TABLE sandbox_legacy_credential_grants (
        tool_id uuid PRIMARY KEY REFERENCES tools(id) ON DELETE CASCADE
    )""")
    op.execute("INSERT INTO sandbox_legacy_credential_grants(tool_id) SELECT id FROM tools")
    op.execute("""CREATE TABLE sandbox_credential_workflow_proofs (
        tool_id uuid NOT NULL REFERENCES tools(id) ON DELETE CASCADE,
        source_sha256 varchar(64) NOT NULL, execution_contract_sha256 varchar(64) NOT NULL,
        runtime varchar(16) NOT NULL CHECK (runtime IN ('deno','sugarbun')),
        last_success_call_id text, last_actor_user_id text,
        raw_access_observed boolean NOT NULL DEFAULT false,
        updated_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY(tool_id,source_sha256,execution_contract_sha256,runtime)
    )""")
    op.execute("""CREATE FUNCTION sandbox_catalog_revision_changed() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        UPDATE sandbox_credential_policy SET catalog_revision=catalog_revision+1 WHERE singleton;
        RETURN NULL;
    END $$""")
    for table, trigger in (
        ("tools", "sandbox_tools_invalidate_credential_review"),
        ("agent_tools", "sandbox_assignments_invalidate_credential_review"),
    ):
        op.execute(f"""CREATE TRIGGER {trigger} BEFORE INSERT OR UPDATE OR DELETE ON {table}
            FOR EACH STATEMENT EXECUTE FUNCTION sandbox_catalog_revision_changed()""")


def downgrade() -> None:
    # Removing the policy would restore raw exports and discard retirement evidence. Roll forward only.
    pass
