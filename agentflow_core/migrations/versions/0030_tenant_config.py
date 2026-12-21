"""Add tenant_config table for per-tenant settings.

A single-row-per-tenant table that holds tenant-scoped configuration which
doesn't fit the per-user / per-provider / per-agent tables. The first tenant-
scoped setting to land here is ``monthly_budget_usd`` — the per-tenant LLM
spend cap — which supersedes the global ``LLM_BUDGET_PER_TENANT`` env var as
the source of truth. ``NULL`` in ``monthly_budget_usd`` means "inherit from
the env default"; a non-null value overrides it.

Shape notes:

- ``id`` is a single fixed UUID seeded at migration time so there is always
  exactly one row per tenant DB. Callers upsert by the fixed id rather than
  inserting a second row.
- ``monthly_budget_usd NUMERIC(10, 2) NULL`` — two decimals is enough for a
  USD cap (no sub-cent precision needed). Range up to ~99M USD covers any
  plausible monthly cap.
- ``updated_by_user_id`` is the Auth0 user id string — same convention as
  ``llm_configurations.updated_by_user_id``. Nullable so the seed row
  doesn't need a synthetic author.
- Uses ``IF NOT EXISTS`` so the migration is safe to re-run during local
  bootstrap loops.

Revision ID: 0030_tenant_config
Revises: 0029_llm_usage_events
Create Date: 2026-04-23
"""

from alembic import op
import sqlalchemy as sa

revision = "0030_tenant_config"
down_revision = "0029_llm_usage_events"
branch_labels = None
depends_on = None
backward_compatible = False


# Fixed id for the singleton row. Every tenant DB has exactly one row, and
# accessors upsert by this id rather than inserting-or-select. Generated
# once and hardcoded so migrations are deterministic.
SINGLETON_ID = "00000000-0000-0000-0000-000000000001"


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS tenant_config (
                id                   UUID PRIMARY KEY,
                monthly_budget_usd   NUMERIC(10, 2) NULL,
                updated_by_user_id   TEXT NULL,
                updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
            """
        )
    )
    # Seed the singleton row so accessors never have to insert-on-read.
    # Cast to UUID because the default bind inference picks VARCHAR, and
    # ``INSERT INTO ... (id) VALUES (%s)`` without an explicit cast fails
    # against a UUID column under psycopg (``DatatypeMismatch``).
    op.execute(
        sa.text("INSERT INTO tenant_config (id) VALUES (CAST(:id AS UUID)) ON CONFLICT (id) DO NOTHING").bindparams(
            id=SINGLETON_ID
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS tenant_config;"))
