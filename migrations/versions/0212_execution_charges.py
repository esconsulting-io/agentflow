"""Persist exact, provider-agnostic execution charge envelopes.

Three charge sources are representable, and the envelope keeps them
distinguishable forever:

- ``rate_card`` — exact, priced meter by meter from the captured card. The
  component costs must sum to ``total_cost_usd`` and ``rate_card_id`` names
  the card.
- ``provider_receipt`` — exact, the provider's own request total. No component
  allocation is invented, so those four columns are zero.
- ``estimated_ceiling`` — the only degraded mode: a conservative upper bound
  recorded because the provider was already paid but its exact charge could
  not be resolved (missing receipt, served-model rollover, a stream that
  terminated early, a dispatch attempt that outlived its process). It takes
  whichever of the two shapes above its basis supports: priced against the
  captured card (``rate_card_id`` set, components sum to the total), or a
  single request-level bound (``rate_card_id`` NULL, components zero).

The charged branch is deliberately independent of ``success``: an execution
that failed or terminated early still owes whatever the provider was already
paid, whether that is an exact batch receipt or a flagged ceiling. Only the
zero-cost branch is gated on ``success IS FALSE``, so a successful execution
can never be recorded as free.

Revision ID: 0212_execution_charges
Revises: 0211_exact_provider_cost_precision
Create Date: 2026-08-22
"""

from __future__ import annotations

import hashlib
import json

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0212_execution_charges"
down_revision = "0211_exact_provider_cost_precision"
branch_labels = None
depends_on = None
backward_compatible = False

_COLUMNS = (
    sa.Column("accounting_contract_version", sa.SmallInteger(), nullable=True),
    sa.Column("usage_event_digest", sa.Text(), nullable=True),
    sa.Column("billable_line_items", postgresql.JSONB(), nullable=True),
    sa.Column("charge_source", sa.Text(), nullable=True),
    sa.Column("charge_currency", sa.Text(), nullable=True),
    sa.Column("charge_digest", sa.Text(), nullable=True),
    sa.Column("charge_source_reference", sa.Text(), nullable=True),
    sa.Column("installation_id", sa.Text(), nullable=True),
    sa.Column("billing_scope_id", sa.Text(), nullable=True),
    sa.Column("credential_version_id", sa.Text(), nullable=True),
    sa.Column("rate_card_id", sa.Text(), nullable=True),
)


def _lock_usage_write_paths() -> None:
    # Keep the lock order aligned with budget activation to avoid deadlocks.
    op.execute(sa.text("LOCK TABLE llm_usage_events IN SHARE ROW EXCLUSIVE MODE"))
    op.execute(sa.text("LOCK TABLE persistence_outbox IN SHARE ROW EXCLUSIVE MODE"))


# The legacy-attribution identity below is frozen from
# ``framework/budget/identity.py`` and ``framework/budget/activation.py`` at
# the time this migration shipped, so the stamped keys join against the same
# ``budget_subjects`` rows the runtime writes. Migrations do not import
# framework code: the framework may refactor, but applied history must not.
_KEY_SCHEMA_VERSION = 1


def _canonical_digest(kind: str, value: object) -> str:
    payload = json.dumps(
        [_KEY_SCHEMA_VERSION, kind, value],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _legacy_subject_key(tenant_name: str) -> str:
    return _canonical_digest("budget_subject", ["default", "default", "tenant", tenant_name])


def _legacy_lineage_key() -> str:
    return _canonical_digest("budget_reporting_lineage", [])


def _legacy_context_document(tenant_name: str, user_id: str | None) -> dict[str, object]:
    subject = {
        "displayName": None,
        "provider": "default",
        "subjectId": tenant_name,
        "subjectType": "tenant",
    }
    return {
        "allowanceOverrideScope": None,
        "allowanceOverrideUsd": None,
        "allowanceSourceVersion": None,
        "attributionSubject": None,
        "enabledGuardrailKinds": ["team", "user"],
        "guardrailIdentity": None
        if user_id is None
        else {
            "primarySubject": subject,
            "sourceVersion": "legacy-event-v1",
            "status": "resolved",
            "teamIds": [],
            "userId": user_id,
        },
        "overridePath": [],
        "policyTemplateId": "default",
        "primarySubject": subject,
        "provider": "default",
        "reportingLineage": [],
    }


def _backfill_legacy_usage_events() -> None:
    """Attribute every pre-cutover usage row to its tenant budget subject.

    The per-row identity depends only on ``(tenant_name, user_id)``, so the
    whole backfill is one set-based UPDATE over the distinct identity pairs --
    not the batched per-row driver whose runtime once timed the migration task
    out. Runs under ``_lock_usage_write_paths`` so no legacy writer can append
    between the identity scan and the UPDATE.
    """
    bind = op.get_bind()
    identity_pairs = bind.execute(
        sa.text(
            """
            SELECT DISTINCT tenant_name, user_id
            FROM llm_usage_events
            WHERE budget_subject_key IS NULL
            """
        )
    ).all()
    if not identity_pairs:
        return

    policy = (
        bind.execute(
            sa.text(
                """
                SELECT active.policy_id, active.active_version, version.policy_digest
                FROM budget_policy_active active
                JOIN budget_policy_versions version
                  ON version.policy_id = active.policy_id
                 AND version.version = active.active_version
                WHERE active.policy_id = 'default'
                """
            )
        )
        .mappings()
        .one()
    )
    subject_keys = {tenant: _legacy_subject_key(tenant) for tenant in {row[0] for row in identity_pairs}}
    bind.execute(
        sa.text(
            """
            WITH rows AS (
                SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS item(
                    subject_key text, subject_id text
                )
            )
            INSERT INTO budget_subjects (subject_key, provider, subject_type, subject_id)
            SELECT subject_key, 'default', 'tenant', subject_id FROM rows
            ON CONFLICT (subject_key) DO NOTHING
            """
        ),
        {
            "rows": json.dumps(
                [{"subject_key": key, "subject_id": tenant} for tenant, key in sorted(subject_keys.items())],
                separators=(",", ":"),
            )
        },
    )
    bind.execute(
        sa.text(
            """
            INSERT INTO budget_reporting_lineages (lineage_key, schema_version, lineage_document)
            VALUES (:lineage_key, 1, '[]'::jsonb)
            ON CONFLICT (lineage_key) DO NOTHING
            """
        ),
        {"lineage_key": _legacy_lineage_key()},
    )
    identities = [
        {
            "tenant_name": tenant,
            "user_id": user_id,
            "subject_key": subject_keys[tenant],
            "context": _legacy_context_document(tenant, user_id),
        }
        for tenant, user_id in identity_pairs
    ]
    bind.execute(
        sa.text(
            """
            WITH identity AS (
                SELECT * FROM jsonb_to_recordset(CAST(:identities AS jsonb)) AS item(
                    tenant_name text, user_id text, subject_key text, context jsonb
                )
            )
            UPDATE llm_usage_events event
            SET usage_event_key = COALESCE(event.usage_event_key, 'legacy:' || event.id::text),
                budget_provider = 'default',
                budget_subject_type = 'tenant',
                budget_subject_id = event.tenant_name,
                budget_subject_key = identity.subject_key,
                attribution_provider = 'default',
                attribution_subject_type = 'tenant',
                attribution_subject_id = event.tenant_name,
                attribution_subject_key = identity.subject_key,
                budget_period_start = date_trunc('month', event.created_at AT TIME ZONE 'UTC')::date,
                budget_policy_id = :policy_id,
                budget_policy_version = :policy_version,
                budget_policy_digest = :policy_digest,
                budget_reporting_lineage = '[]'::jsonb,
                budget_context_snapshot = identity.context,
                requested_model_name = COALESCE(event.requested_model_name, event.model_name),
                resolved_model_name = COALESCE(event.resolved_model_name, event.model_name),
                served_model_name = COALESCE(event.served_model_name, event.model_name),
                operation_name = COALESCE(event.operation_name, 'legacy')
            FROM identity
            WHERE event.budget_subject_key IS NULL
              AND event.tenant_name = identity.tenant_name
              AND event.user_id IS NOT DISTINCT FROM identity.user_id
            """
        ),
        {
            "identities": json.dumps(identities, separators=(",", ":")),
            "policy_id": str(policy["policy_id"]),
            "policy_version": int(policy["active_version"]),
            "policy_digest": str(policy["policy_digest"]),
        },
    )
    bind.execute(
        sa.text(
            """
            UPDATE budget_legacy_capture
            SET processed_at = now()
            WHERE source_table = 'llm_usage_events'
              AND processed_at IS NULL
            """
        )
    )


def _assert_safe_cutover() -> None:
    # The backfill above owns historical rows; what remains refusable is the
    # queued append path. A queued write from a pre-cutover process would
    # insert a row violating the envelope constraint after this migration, so
    # it must drain through the old code before the cutover.
    pending = (
        op.get_bind()
        .execute(
            sa.text(
                """
                SELECT
                    (
                        SELECT count(*)
                        FROM llm_usage_events
                        WHERE budget_subject_key IS NULL
                    ) AS historical_usage_events,
                    (
                        SELECT count(*)
                        FROM persistence_outbox
                        WHERE handler = 'record_llm_usage'
                          AND (
                              payload->>'accounting_contract_version' IS DISTINCT FROM '1'
                              OR usage_budget_subject_key IS NULL
                          )
                    ) AS queued_usage_writes
                """
            )
        )
        .mappings()
        .one()
    )
    historical_usage_events = int(pending["historical_usage_events"])
    queued_usage_writes = int(pending["queued_usage_writes"])
    if historical_usage_events or queued_usage_writes:
        raise RuntimeError(
            "Cannot upgrade 0212_execution_charges safely: "
            f"{historical_usage_events} historical usage event(s) still require budget backfill; "
            f"{queued_usage_writes} queued usage write(s) still require pre-cutover drain"
        )


def upgrade() -> None:
    # Hold both append paths stable through the backfill and transactional DDL
    # so a legacy writer cannot race the cutover and become stranded afterward.
    _lock_usage_write_paths()
    _backfill_legacy_usage_events()
    _assert_safe_cutover()
    for column in _COLUMNS:
        op.add_column("llm_usage_events", column)
    # Keep historical rows untouched while enforcing the exact contract for
    # every write after this migration. The constraint intentionally remains
    # NOT VALID: pre-cutover rows are historical evidence, while PostgreSQL
    # still applies the constraint to all inserts and updates immediately.
    op.create_check_constraint(
        "llm_usage_events_execution_charge_envelope_check",
        "llm_usage_events",
        """
        COALESCE((
            accounting_contract_version = 1
            AND usage_event_digest ~ '^[0-9a-f]{64}$'
            AND (
                (
                    success IS FALSE
                    AND billable_line_items IS NULL
                    AND charge_source IS NULL
                    AND charge_currency IS NULL
                    AND charge_digest IS NULL
                    AND charge_source_reference IS NULL
                    AND installation_id IS NULL
                    AND billing_scope_id IS NULL
                    AND credential_version_id IS NULL
                    AND rate_card_id IS NULL
                    AND input_cost_usd = 0
                    AND output_cost_usd = 0
                    AND cached_cost_usd = 0
                    AND cache_write_cost_usd = 0
                    AND total_cost_usd = 0
                )
                OR (
                    jsonb_typeof(billable_line_items) = 'array'
                    AND jsonb_array_length(billable_line_items) > 0
                    AND charge_source IN ('rate_card', 'provider_receipt', 'estimated_ceiling')
                    AND charge_currency = 'USD'
                    AND charge_digest ~ '^[0-9a-f]{64}$'
                    AND charge_source_reference IS NOT NULL
                    AND charge_source_reference <> ''
                    AND charge_source_reference = btrim(charge_source_reference)
                    AND installation_id IS NOT NULL
                    AND installation_id <> ''
                    AND installation_id = btrim(installation_id)
                    AND billing_scope_id IS NOT NULL
                    AND billing_scope_id <> ''
                    AND billing_scope_id = btrim(billing_scope_id)
                    AND credential_version_id IS NOT NULL
                    AND credential_version_id <> ''
                    AND credential_version_id = btrim(credential_version_id)
                    AND (
                        (
                            charge_source IN ('rate_card', 'estimated_ceiling')
                            AND input_cost_usd + output_cost_usd + cached_cost_usd + cache_write_cost_usd
                                = total_cost_usd
                            AND rate_card_id IS NOT NULL
                            AND rate_card_id <> ''
                            AND rate_card_id = btrim(rate_card_id)
                            AND rate_card_id = charge_source_reference
                        )
                        OR (
                            charge_source IN ('provider_receipt', 'estimated_ceiling')
                            AND input_cost_usd = 0
                            AND output_cost_usd = 0
                            AND cached_cost_usd = 0
                            AND cache_write_cost_usd = 0
                            AND rate_card_id IS NULL
                        )
                    )
                )
            )
        ), FALSE)
        """,
        postgresql_not_valid=True,
    )
    op.execute(
        sa.text(
            """
            CREATE FUNCTION reject_exact_execution_charge_mutation()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $$
            BEGIN
                IF OLD.accounting_contract_version = 1 THEN
                    RAISE EXCEPTION 'exact execution-charge events are immutable'
                        USING ERRCODE = '55000';
                END IF;
                IF NEW.accounting_contract_version = 1 THEN
                    RAISE EXCEPTION 'exact execution-charge events are immutable'
                        USING ERRCODE = '55000';
                END IF;
                RETURN NEW;
            END;
            $$
            """
        )
    )
    # DELETE is deliberately unguarded, matching 0208's counter-input trigger:
    # test fixtures legitimately clear the ledger, and a production delete is
    # already fenced by role grants. UPDATE immutability is the audit property
    # the charge evidence needs -- a recorded charge can never be rewritten.
    op.execute(
        sa.text(
            """
            CREATE TRIGGER llm_usage_events_exact_charge_immutable
            BEFORE UPDATE ON llm_usage_events
            FOR EACH ROW EXECUTE FUNCTION reject_exact_execution_charge_mutation()
            """
        )
    )


def downgrade() -> None:
    # Prevent an exact event or queued envelope from racing the evidence check
    # and losing its charge columns during the transactional downgrade.
    _lock_usage_write_paths()
    has_charge_evidence = (
        op.get_bind()
        .execute(
            sa.text(
                """
            SELECT EXISTS (
                SELECT 1
                FROM llm_usage_events
                WHERE billable_line_items IS NOT NULL
                   OR accounting_contract_version IS NOT NULL
                   OR usage_event_digest IS NOT NULL
                   OR charge_source IS NOT NULL
                   OR charge_currency IS NOT NULL
                   OR charge_digest IS NOT NULL
                   OR charge_source_reference IS NOT NULL
                   OR installation_id IS NOT NULL
                   OR billing_scope_id IS NOT NULL
                   OR credential_version_id IS NOT NULL
                   OR rate_card_id IS NOT NULL
            )
            OR EXISTS (
                SELECT 1
                FROM persistence_outbox
                WHERE handler = 'record_llm_usage'
                  AND payload->>'accounting_contract_version' = '1'
            )
            """
            )
        )
        .scalar_one()
    )
    if has_charge_evidence:
        raise RuntimeError(
            "Cannot downgrade 0212_execution_charges safely while exact execution-charge evidence exists"
        )
    op.execute(sa.text("DROP TRIGGER llm_usage_events_exact_charge_immutable ON llm_usage_events"))
    op.execute(sa.text("DROP FUNCTION reject_exact_execution_charge_mutation()"))
    op.drop_constraint(
        "llm_usage_events_execution_charge_envelope_check",
        "llm_usage_events",
        type_="check",
    )
    for column in reversed(_COLUMNS):
        op.drop_column("llm_usage_events", column.name)
