"""Preserve saved tenant caps and index durable user admission evidence.

Only an untouched system-seeded policy with no enrolled authority is repaired.
Human edits and already-enrolled authorities are never overwritten. Historical
policy versions and usage are retained. This runs through normal Alembic deploys.
"""

from decimal import Decimal
import hashlib
import json

from alembic import op
import sqlalchemy as sa

revision = "0229_user_admission_policy"
down_revision = "0228_drop_maintenance_workload_budget"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            sa.text("""
            CREATE INDEX CONCURRENTLY IF NOT EXISTS provider_attempt_human_budget_idx
            ON provider_attempt_evidence
                (tenant_name, budget_period_start, (evidence #>> '{dispatch_evidence,funding,user_id}'))
            WHERE evidence #>> '{dispatch_evidence,funding,principal_type}'='human'
        """)
        )
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    connection = op.get_bind()
    # Lock the active head first, matching normal policy editors and cutover.
    connection.execute(sa.text("SELECT policy_id FROM budget_policy_active WHERE policy_id='default' FOR UPDATE"))
    row = (
        connection.execute(
            sa.text("""
        SELECT v.policy_document, t.monthly_budget_usd
        FROM budget_policy_active a
        JOIN budget_policy_versions v ON v.policy_id=a.policy_id AND v.version=a.active_version
        JOIN tenant_config t ON t.id='00000000-0000-0000-0000-000000000001'
        WHERE a.policy_id='default' AND a.active_version=1 AND a.lock_version=1
            AND a.updated_by_user_id='agentflow-system' AND v.created_by_user_id='agentflow-system'
            AND t.monthly_budget_usd IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM budget_policy_versions WHERE policy_id='default' AND version>1)
            AND NOT EXISTS (SELECT 1 FROM funder_authorities WHERE policy_template_id='default')
    """)
        )
        .mappings()
        .one_or_none()
    )
    if row is None or Decimal(row["policy_document"]["monthly_cap_usd"]) == row["monthly_budget_usd"]:
        return
    document = dict(row["policy_document"])
    document["monthly_cap_usd"] = format(row["monthly_budget_usd"].quantize(Decimal("0.00000001")), "f")
    serialized = json.dumps(document, sort_keys=True, separators=(",", ":"))
    connection.execute(
        sa.text("""
        INSERT INTO budget_policy_versions(policy_id,version,policy_document,policy_digest,created_by_user_id)
        VALUES ('default',2,CAST(:document AS jsonb),:digest,'migration:0229_user_admission_policy')
    """),
        {"document": serialized, "digest": hashlib.sha256(serialized.encode()).hexdigest()},
    )
    connection.execute(
        sa.text("""
        UPDATE budget_policy_active SET active_version=2,lock_version=2,
            updated_by_user_id='migration:0229_user_admission_policy',updated_at=now()
        WHERE policy_id='default'
    """)
    )


def downgrade() -> None:
    # Restoring the incorrect cap would discard administrator intent. Retain
    # that forward-only data repair and its immutable policy-version history.
    with op.get_context().autocommit_block():
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS provider_attempt_human_budget_idx"))
