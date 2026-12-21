"""Enable aggregate query telemetry in each tenant database.

Revision ID: 0148_database_query_telemetry
Revises: 0147_normalize_tenant_schema_signatures
"""

from alembic import op
import sqlalchemy as sa

revision = "0148_database_query_telemetry"
down_revision = "0147_normalize_tenant_schema_signatures"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # The PostgreSQL server must preload pg_stat_statements. Installing the
    # extension per database exposes its aggregate views to the tenant-scoped
    # operator report without adding application request-path instrumentation.
    op.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pg_stat_statements WITH SCHEMA public"))


def downgrade() -> None:
    # Intentionally inert. The extension may be used by database operators or
    # other observability tooling, and dropping it would discard accumulated
    # statistics for the database. Removing the report code is sufficient to
    # roll back the AgentFlow surface safely.
    pass
