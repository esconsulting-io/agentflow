"""Add tenant_config.agent_display_names JSONB for per-agent display overrides.

The chat surface renders each agent's display name from a server-resolved
``display_name`` value (see ``framework.agents.display_name``). The
resolver precedence is:

    1. tenant override — this JSONB map: ``{agent_name: display_name}``
    2. decorator label — ``@agent(label=...)`` / ``@sub_agent(label=...)``
    3. humanized agent name (camelCase split + " Agent" suffix)

A JSONB map (not a single VARCHAR) lets one tenant rename multiple
agents — e.g. "Records Agent" → "Customers Agent" and "Research Agent" →
"Contoso Insights" — without growing the schema each time. The column is
``NOT NULL DEFAULT '{}'::jsonb`` so reads never have to handle NULL and
the resolver can fall through cleanly to the decorator label when a key
is absent.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0070_tenant_agent_display_names"
down_revision = "0069_normalize_cp_error_info"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "tenant_config",
        sa.Column(
            "agent_display_names",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("tenant_config", "agent_display_names")
