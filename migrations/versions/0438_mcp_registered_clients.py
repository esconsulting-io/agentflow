"""Cache encrypted OAuth dynamic registrations per MCP server, issuer and redirect.

An additive table preserves all existing credentials and pending flows. The FK
cascades registrations when their owning MCP server is deleted.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0438_mcp_registered_clients"
down_revision = "0437_drop_tenant_integrations"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "mcp_registered_oauth_clients",
        sa.Column(
            "server_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("mcp_servers.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("client_key", sa.String(64), primary_key=True),
        sa.Column("issuer", sa.Text(), nullable=False),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column("encrypted_payload", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("client_key ~ '^[0-9a-f]{64}$'", name="check_mcp_registered_oauth_client_key"),
        sa.CheckConstraint(
            "jsonb_typeof(encrypted_payload) = 'object'", name="check_mcp_registered_oauth_client_payload"
        ),
    )


def downgrade() -> None:
    op.drop_table("mcp_registered_oauth_clients")
