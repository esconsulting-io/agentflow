"""Retire live cutover writers and retain the exact opening ledger of upgraded installations."""

from alembic import op

revision = "0388_budget_opening_ledger"
down_revision = "0387_approval_dispatch_wait"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '5min'")
    op.execute("""
        LOCK TABLE provider_attempt_evidence, funder_attempt_bindings, llm_usage_events,
            llm_usage_adjustments, persistence_outbox, historical_exposure_holds,
            historical_exposure_exclusions, funder_authorities, funder_rebuild_runs
        IN SHARE ROW EXCLUSIVE MODE
    """)
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM tenant_config WHERE monthly_budget_usd IS NOT NULL) THEN
                IF NOT EXISTS (SELECT FROM budget_policy_active a JOIN budget_policy_versions v
                    ON v.policy_id=a.policy_id AND v.version=a.active_version WHERE a.policy_id='default') THEN
                    RAISE EXCEPTION 'Initialize the retained tenant cap into the active policy before upgrade';
                END IF;
            END IF;
            IF EXISTS (SELECT FROM persistence_outbox WHERE handler='record_llm_usage') THEN
                RAISE EXCEPTION 'Drain the usage outbox before retiring budget cutover writers';
            END IF;
            IF EXISTS (
                SELECT FROM historical_exposure_holds h JOIN provider_attempt_evidence p USING (attempt_id)
                WHERE p.phase IN ('dispatchable','unknown') OR (p.phase='settled' AND NOT EXISTS (
                    SELECT FROM llm_usage_events u WHERE u.provider_attempt_id=p.attempt_id))
            ) THEN
                RAISE EXCEPTION 'Settle retained historical exposure before retiring its reserve';
            END IF;
            IF EXISTS (
                SELECT FROM provider_attempt_evidence p
                WHERE NOT EXISTS (SELECT FROM funder_attempt_bindings b WHERE b.attempt_id=p.attempt_id)
                  AND (p.phase IN ('dispatchable','unknown') OR
                      (p.phase='settled' AND NOT EXISTS (SELECT FROM llm_usage_events u
                          WHERE u.provider_attempt_id=p.attempt_id)))
                  AND NOT EXISTS (SELECT FROM legacy_attempt_cutoff c WHERE c.attempt_id=p.attempt_id)
                  AND NOT EXISTS (SELECT FROM historical_exposure_exclusions x
                      WHERE x.attempt_id=p.attempt_id AND x.evidence_digest=p.evidence_digest)
            ) THEN
                RAISE EXCEPTION 'Resolve unbound provider exposure before retiring budget cutover writers';
            END IF;
            IF EXISTS (SELECT FROM funder_authorities WHERE lease_until > clock_timestamp()
                AND status='rebuilding') THEN
                RAISE EXCEPTION 'Wait for active budget rebuild leases before upgrading';
            END IF;
        END $$
    """)
    op.execute("ALTER TABLE tenant_config DROP COLUMN monthly_budget_usd")
    # Preserve opening charges without assigning an invented provider attempt to older receipts.
    # New receipts for a previously accepted, unbound historical attempt remain attributable.
    op.execute("""
        CREATE TABLE budget_opening_receipts (
            usage_event_id uuid PRIMARY KEY REFERENCES llm_usage_events(id)
        )
    """)
    op.execute("""
        INSERT INTO budget_opening_receipts
        SELECT u.id FROM llm_usage_events u WHERE NOT EXISTS (
            SELECT FROM funder_attempt_bindings b WHERE b.attempt_id=u.provider_attempt_id)
    """)
    op.execute("""
        CREATE TABLE budget_opening_attempts (
            attempt_id uuid PRIMARY KEY REFERENCES provider_attempt_evidence(attempt_id)
        )
    """)
    op.execute("""
        INSERT INTO budget_opening_attempts
        SELECT attempt_id FROM (
            SELECT attempt_id FROM legacy_attempt_cutoff
            UNION SELECT attempt_id FROM historical_exposure_exclusions
            UNION SELECT attempt_id FROM historical_exposure_holds
            UNION SELECT u.provider_attempt_id FROM budget_opening_receipts r
                JOIN llm_usage_events u ON u.id=r.usage_event_id WHERE u.provider_attempt_id IS NOT NULL
        ) accepted WHERE NOT EXISTS (
            SELECT FROM funder_attempt_bindings b WHERE b.attempt_id=accepted.attempt_id)
    """)
    op.execute("""
        CREATE VIEW budget_opening_usage AS
            SELECT usage_event_id FROM budget_opening_receipts
            UNION ALL
            SELECT u.id FROM budget_opening_attempts a JOIN llm_usage_events u ON u.provider_attempt_id=a.attempt_id
            WHERE NOT EXISTS (SELECT FROM budget_opening_receipts r WHERE r.usage_event_id=u.id)
    """)
    # Keep the evidence behind old rebuild checksums. New checkpoints contain only the current opening amount.
    op.execute("""
        CREATE TABLE budget_cutover_rebuild_receipts AS
        SELECT run_id, legacy_revision, legacy_event_count, legacy_settled_usd,
            legacy_reserved_usd, legacy_active_attempts FROM funder_rebuild_runs
    """)
    op.execute("ALTER TABLE budget_cutover_rebuild_receipts ADD PRIMARY KEY (run_id)")
    for table in ("budget_opening_receipts", "budget_opening_attempts", "budget_cutover_rebuild_receipts"):
        op.execute(f"""
            CREATE TRIGGER financial_cohort_immutable BEFORE INSERT OR UPDATE OR DELETE ON {table}
            FOR EACH ROW EXECUTE FUNCTION reject_provider_attempt_transition_mutation()
        """)
    op.execute("DROP TRIGGER funder_legacy_ledger_fence ON llm_usage_events")
    op.execute("DROP TRIGGER funder_legacy_adjustment_fence ON llm_usage_adjustments")
    op.execute("DROP TRIGGER funder_legacy_attempt_fence ON provider_attempt_evidence")
    op.execute("DROP TRIGGER historical_exposure_retained ON historical_exposure_holds")
    op.execute("DROP TRIGGER historical_exposure_excluded ON historical_exposure_exclusions")
    op.execute("DROP TRIGGER historical_exposure_no_enrollment ON funder_attempt_bindings")
    op.execute("DROP TRIGGER reject_legacy_attempt_enrollment ON funder_attempt_bindings")
    for table in ("historical_exposure_holds", "historical_exposure_exclusions"):
        op.execute(f"DROP TRIGGER historical_treatment_exclusive ON {table}")
    for function in (
        "reject_legacy_attempt_enrollment",
        "fence_historical_treatment",
        "reject_historical_exposure_enrollment",
        "fence_legacy_funder_ledger",
        "fence_legacy_funder_adjustment",
        "fence_legacy_funder_attempt",
        "retain_historical_exposure",
        "exclude_historical_exposure",
    ):
        op.execute(f"DROP FUNCTION {function}()")
    for table in ("historical_exposure_holds", "historical_exposure_exclusions"):
        op.execute(f"""
            CREATE TRIGGER historical_treatment_closed BEFORE INSERT ON {table}
            FOR EACH ROW EXECUTE FUNCTION reject_provider_attempt_transition_mutation()
        """)
    # A prior checkpoint cannot certify a projection across the new accounting contract.
    op.execute("""
        UPDATE funder_authorities SET status='rebuilding', lease_until=NULL, lease_token=NULL, reconciled_at=NULL,
            legacy_revision=legacy_revision+1 WHERE status<>'retired'
              AND (legacy_dirty OR status='rebuilding' OR EXISTS (
                SELECT FROM budget_opening_usage o JOIN llm_usage_events u ON u.id=o.usage_event_id
                WHERE u.tenant_name=funder_authorities.tenant_name
                    AND (u.budget_subject_key=funder_authorities.subject_key OR
                        (funder_authorities.include_unscoped AND u.budget_subject_key IS NULL))
                    AND coalesce(u.budget_period_start,date_trunc('month',u.created_at AT TIME ZONE 'UTC')::date)
                        =funder_authorities.period_start))
    """)
    op.execute("ALTER TABLE funder_authorities RENAME COLUMN legacy_revision TO opening_revision")
    op.execute("ALTER TABLE funder_authorities DROP COLUMN track_legacy, DROP COLUMN legacy_dirty")
    op.execute("ALTER TABLE funder_rebuild_runs RENAME COLUMN legacy_revision TO opening_revision")
    op.execute("ALTER TABLE funder_rebuild_runs RENAME COLUMN legacy_settled_usd TO opening_settled_usd")
    op.execute("""
        ALTER TABLE funder_rebuild_runs DROP COLUMN legacy_event_count,
            DROP COLUMN legacy_reserved_usd, DROP COLUMN legacy_active_attempts
    """)
    op.execute("""
        CREATE FUNCTION prevent_opening_attempt_reenrollment() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF EXISTS (SELECT FROM budget_opening_attempts WHERE attempt_id=NEW.attempt_id) THEN
                RAISE EXCEPTION 'Opening attempt already belongs to the frozen ledger' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER budget_binding_excludes_opening BEFORE INSERT ON funder_attempt_bindings
        FOR EACH ROW EXECUTE FUNCTION prevent_opening_attempt_reenrollment()
    """)
    # Pre-contract receipts can still have nullable charge metadata. Freeze those source rows too.
    op.execute("""
        CREATE FUNCTION preserve_budget_opening_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF EXISTS (SELECT FROM budget_opening_receipts WHERE usage_event_id=OLD.id) THEN
                RAISE EXCEPTION 'Opening budget receipt is immutable' USING ERRCODE='55000';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER budget_opening_receipt_immutable BEFORE UPDATE ON llm_usage_events
        FOR EACH ROW WHEN (OLD.accounting_contract_version IS DISTINCT FROM 1)
        EXECUTE FUNCTION preserve_budget_opening_receipt()
    """)
    op.execute("""
        CREATE FUNCTION require_budget_binding_for_dispatch() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.phase='dispatchable' AND NOT EXISTS (
                SELECT FROM funder_attempt_bindings b WHERE b.attempt_id=NEW.attempt_id
            ) THEN
                RAISE EXCEPTION 'A provider dispatch requires a funder binding' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER budget_binding_before_dispatch BEFORE INSERT OR UPDATE OF phase ON provider_attempt_evidence
        FOR EACH ROW EXECUTE FUNCTION require_budget_binding_for_dispatch()
    """)
    op.execute("""
        CREATE FUNCTION require_budget_binding_for_charge() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.total_cost_usd<>0 AND NOT EXISTS (
                SELECT FROM funder_attempt_bindings b WHERE b.attempt_id=NEW.provider_attempt_id
            ) AND NOT EXISTS (
                SELECT FROM budget_opening_attempts a WHERE a.attempt_id=NEW.provider_attempt_id
            ) THEN
                RAISE EXCEPTION 'A charge requires an enrolled attempt' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER budget_binding_for_charge AFTER INSERT ON llm_usage_events
            FOR EACH ROW EXECUTE FUNCTION require_budget_binding_for_charge()
    """)
    op.execute("""
        CREATE FUNCTION invalidate_budget_opening() RETURNS trigger LANGUAGE plpgsql AS $$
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
                status='rebuilding', reconciled_at=NULL
            FROM budget_opening_usage o JOIN llm_usage_events u ON u.id=o.usage_event_id
            WHERE o.usage_event_id=event_id AND a.status<>'retired' AND a.tenant_name=u.tenant_name
              AND (a.subject_key=u.budget_subject_key OR (a.include_unscoped AND u.budget_subject_key IS NULL))
              AND a.period_start=coalesce(u.budget_period_start,
                    date_trunc('month',u.created_at AT TIME ZONE 'UTC')::date);
            RETURN NULL;
        END $$
    """)
    for table in ("llm_usage_adjustments", "llm_usage_events"):
        op.execute(f"""
            CREATE TRIGGER budget_opening_changed AFTER INSERT ON {table}
                FOR EACH ROW EXECUTE FUNCTION invalidate_budget_opening()
        """)


def downgrade() -> None:
    raise RuntimeError("Budget cutover retirement retains a frozen financial history and requires a forward repair")
