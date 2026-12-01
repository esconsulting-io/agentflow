"""Drop ``tenant_integrations``.

Revision 0434 copied every live integration credential into workspace ``connections``; no code reads or writes
``tenant_integrations`` since then. Its remaining rows (soft-deleted and inactive credentials, retired integration
ids, and the copied originals) are deleted with it. A tenant whose table is already absent is unchanged.

Downgrade recreates the table, its partial unique index and its soft-delete index as revision 0434 left them, but
empty: dropped credentials are not restored. The workspace connections remain the credentials of record.

``backward_compatible = True``: the release that applied 0434 already reads and writes credentials only through
``connections``.

Revision ID: 0437_drop_tenant_integrations
Revises: 0436_retire_update_plan
Create Date: 2026-12-01
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0437_drop_tenant_integrations"
down_revision = "0436_retire_update_plan"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS tenant_integrations"))


def downgrade() -> None:
    # Dropped rows are not restored; the table comes back empty.
    op.execute(
        sa.text(
            """
            CREATE TABLE tenant_integrations (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                integration_id VARCHAR(64) NOT NULL,
                encrypted_credentials JSONB NOT NULL DEFAULT '{}'::jsonb,
                credentials_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                status VARCHAR(32) NOT NULL DEFAULT 'unconfigured',
                last_tested_at TIMESTAMPTZ,
                last_test_error TEXT,
                is_active BOOLEAN NOT NULL DEFAULT true,
                created_by_user_id VARCHAR(255) NOT NULL,
                updated_by_user_id VARCHAR(255) NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                deleted_at TIMESTAMPTZ
            );
            CREATE UNIQUE INDEX uq_tenant_integrations_active
                ON tenant_integrations (integration_id) WHERE deleted_at IS NULL;
            CREATE INDEX ix_tenant_integrations_deleted ON tenant_integrations (deleted_at);
            """
        )
    )
