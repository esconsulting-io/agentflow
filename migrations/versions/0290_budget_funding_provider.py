"""Record which provider funds each tenant so a withdrawn extension fails closed.

Without this record, a tenant whose extension stops registering its budget
primary context silently falls back to a fresh core ``default`` funder: caps
reset and spend splits across funders. Admission compares the recorded provider
with the resolved context; only an explicit administrator re-enrollment moves a
tenant from an extension funder back to the core default.
"""

from alembic import op

revision = "0290_budget_funding_provider"
down_revision = "0285_nonblocking_questions"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("""
        CREATE TABLE budget_funding_provider (
            tenant_name TEXT PRIMARY KEY CHECK (tenant_name <> ''),
            provider TEXT NOT NULL CHECK (provider <> ''),
            recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    # Existing extension-funded tenants must be protected from the first deploy.
    # An enrolled funder names its provider when it is tenant-wide or scope-owned;
    # otherwise its admitted attempts do. An extension provider wins over core.
    op.execute("""
        INSERT INTO budget_funding_provider(tenant_name, provider)
        SELECT DISTINCT ON (a.tenant_name) a.tenant_name, p.provider
        FROM funder_authorities a
        CROSS JOIN LATERAL (
            SELECT coalesce(a.unscoped_provider, a.cap_scope_provider, (
                SELECT e.budget_provider FROM provider_attempt_evidence e
                WHERE e.tenant_name=a.tenant_name AND e.budget_subject_key=a.subject_key
                    AND e.budget_provider IS NOT NULL
                LIMIT 1)) AS provider
        ) p
        WHERE p.provider IS NOT NULL
        ORDER BY a.tenant_name, p.provider = 'default', a.period_start DESC
    """)
    op.execute("SET LOCAL statement_timeout = DEFAULT")
    op.execute("SET LOCAL lock_timeout = DEFAULT")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS budget_funding_provider")
