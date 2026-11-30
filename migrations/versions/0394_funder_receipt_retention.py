"""Checkpoint closed-month Redis receipt cleanup and reopen it on late financial evidence."""

from alembic import op

revision = "0394_funder_receipt_retention"
down_revision = "0393_sandbox_credential_cutover"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("""
            CREATE INDEX CONCURRENTLY IF NOT EXISTS provider_attempt_unresolved_funder_idx
            ON provider_attempt_evidence(tenant_name,budget_subject_key,budget_period_start,attempt_id)
            WHERE phase IN ('pre_dispatch','dispatchable','unknown')
        """)
    op.execute("SET LOCAL lock_timeout='5s'")
    op.execute("""
        CREATE TABLE funder_period_retirements (
            run_id uuid PRIMARY KEY REFERENCES funder_rebuild_runs(run_id) ON DELETE RESTRICT,
            close_epoch bigint NOT NULL CHECK(close_epoch>0),
            generation_cursor uuid,
            binding_cursor bigint NOT NULL DEFAULT 0 CHECK(binding_cursor>=0),
            event_cursor bigint NOT NULL DEFAULT 0 CHECK(event_cursor>=0),
            started_at timestamptz NOT NULL DEFAULT now(),
            completed_at timestamptz
        )
    """)
    op.execute("""
        CREATE INDEX funder_period_retirements_pending_idx ON funder_period_retirements(started_at,run_id)
        WHERE completed_at IS NULL
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION invalidate_budget_opening() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE event_id uuid;
        BEGIN
            IF TG_TABLE_NAME='llm_usage_adjustments' THEN
                event_id := NEW.usage_event_id;
                IF NOT EXISTS (SELECT FROM budget_opening_usage WHERE usage_event_id=event_id)
                   AND NOT EXISTS (SELECT FROM llm_usage_events u JOIN funder_attempt_bindings b
                      ON b.attempt_id=u.provider_attempt_id WHERE u.id=event_id) THEN
                    RAISE EXCEPTION 'A correction requires an accounted receipt' USING ERRCODE='23514',
                        CONSTRAINT='llm_usage_adjustments_funder_binding';
                END IF;
            ELSE event_id := NEW.id;
            END IF;
            UPDATE funder_authorities a SET opening_revision=opening_revision+1,
                status='rebuilding', reconciled_at=NULL,
                lease_token=CASE WHEN a.status='retired' THEN NULL ELSE a.lease_token END,
                lease_until=CASE WHEN a.status='retired' THEN NULL ELSE a.lease_until END
            FROM budget_opening_usage o JOIN llm_usage_events u ON u.id=o.usage_event_id
            WHERE o.usage_event_id=event_id AND a.tenant_name=u.tenant_name
              AND (a.status<>'retired' OR EXISTS(SELECT FROM funder_rebuild_runs r WHERE r.run_id=a.lease_token
                    AND r.completed_at IS NOT NULL AND r.generation=a.generation AND a.epoch=r.epoch+1))
              AND (a.subject_key=u.budget_subject_key OR (a.include_unscoped AND u.budget_subject_key IS NULL))
              AND a.period_start=coalesce(u.budget_period_start,
                    date_trunc('month',u.created_at AT TIME ZONE 'UTC')::date);
            RETURN NULL;
        END $$
    """)
    op.execute("REVOKE ALL ON funder_period_retirements FROM PUBLIC")
    op.execute("GRANT SELECT,INSERT,UPDATE ON funder_period_retirements TO agentflow_budget_recovery")


def downgrade() -> None:
    raise RuntimeError("Retained financial cleanup certificates require an explicit recovery review before downgrade")
