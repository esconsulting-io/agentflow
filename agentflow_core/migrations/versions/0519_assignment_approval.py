"""Move delegation policy onto each existing assignment, including archived links."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from migrations.irreversible import IrreversibleMigration

revision = "0519_assignment_approval"
down_revision = "0518_team_wiki_scope"
branch_labels = None
depends_on = None
backward_compatible = False
incompatible_reason = (
    "A single child flag cannot represent independent parent overrides. Concurrent legacy writes would silently "
    "change the effective approval policy. Stop old writers before migration. Approved by Justin Swansburg."
)


def upgrade() -> None:
    op.add_column("agent_subagents", sa.Column("config", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")))
    op.execute("""
    DO $$ BEGIN
        IF EXISTS (SELECT FROM agents WHERE extra_metadata ? 'require_approval'
                   AND jsonb_typeof(extra_metadata->'require_approval') IS DISTINCT FROM 'boolean') THEN
            RAISE EXCEPTION 'Invalid agent require_approval setting';
        END IF;
    END $$""")
    op.execute("""
        UPDATE agent_subagents r
        SET config = jsonb_build_object('require_approval', a.extra_metadata->'require_approval')
        FROM agents a WHERE r.child_id=a.id AND a.extra_metadata ? 'require_approval'
    """)
    op.execute(
        "UPDATE agents SET extra_metadata = extra_metadata - 'require_approval' "
        "WHERE extra_metadata ? 'require_approval'"
    )


def downgrade() -> None:
    raise IrreversibleMigration("Independent parent policies cannot be represented by a single child setting.")
