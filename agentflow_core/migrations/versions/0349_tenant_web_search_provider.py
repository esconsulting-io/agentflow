"""Add the tenant's web search provider selection to ``tenant_config``.

Revision ID: 0349_tenant_web_search_provider
Revises: 0348_view_slides_to_view_file
Create Date: 2026-11-17

``web_search_provider`` names the integration ``search_web`` calls for the tenant. Null means no selection: a
tenant with exactly one configured web search provider uses it. Values are validated against the web search
integration manifests on write and on read, so adding a provider needs no migration.
"""

from alembic import op
import sqlalchemy as sa

revision = "0349_tenant_web_search_provider"
down_revision = "0348_view_slides_to_view_file"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("tenant_config", sa.Column("web_search_provider", sa.String(length=32), nullable=True))


def downgrade() -> None:
    op.drop_column("tenant_config", "web_search_provider")
