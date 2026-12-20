"""Add ``agent_mcp_grants.login_issuer``: the identity provider that signed the connection's user in.

``user_id`` is the provider's subject, which is unique only within one issuer. The column holds the verified issuer
without a trailing slash, as principal IDs do.

Existing rows stay NULL: no migration can know which provider was configured when a connection was made. The
application records the issuer once that provider renews the connection's stored sign-in for the same user. Writers
from before this revision also leave NULL, so they keep working during a rollout.

Revision ID: 0513_agent_mcp_grant_login_issuer
Revises: 0512_retire_create_artifact
Create Date: 2026-12-20
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0513_agent_mcp_grant_login_issuer"
down_revision = "0512_retire_create_artifact"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("agent_mcp_grants", sa.Column("login_issuer", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("agent_mcp_grants", "login_issuer")
