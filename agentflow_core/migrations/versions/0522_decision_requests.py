"""Keep external decisions in the tenant database and distinguish inbox grants."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from agentflow_core.migrations.irreversible import IrreversibleMigration
from agentflow_core.migrations.online_index_v1 import create_index_concurrently

revision = "0522_decision_requests"
down_revision = "0521_execute_code"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    # Build before transactional DDL so a failed deployment can retry the whole revision.
    create_index_concurrently(
        "idx_nonblocking_questions_user_created",
        "CREATE INDEX CONCURRENTLY idx_nonblocking_questions_user_created "
        "ON nonblocking_questions (user_id, created_at, id)",
    )
    create_index_concurrently(
        "idx_nonblocking_questions_user_pending",
        "CREATE INDEX CONCURRENTLY idx_nonblocking_questions_user_pending "
        "ON nonblocking_questions (user_id, created_at, id) WHERE status = 'pending'",
    )

    op.create_table(
        "decision_requests",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(512), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("context", sa.String(4000)),
        sa.Column("questions", JSONB, nullable=False),
        sa.Column("recommended_option_id", sa.String(64)),
        sa.Column("source", sa.String(80), nullable=False),
        sa.Column("link", sa.Text()),
        sa.Column("due_at", sa.DateTime(timezone=True)),
        sa.Column("client_id", sa.Text()),
        sa.Column("idempotency_key", sa.String(200), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("answers", JSONB),
        sa.Column("responder", sa.String(512)),
        sa.Column("answered_via", sa.String(8)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("user_id", "idempotency_key", name="uq_decision_requests_user_key"),
        sa.CheckConstraint(
            "jsonb_typeof(questions) = 'array' AND jsonb_array_length(questions) = 1 "
            'AND questions @> \'[{"id":"choice"}]\'::jsonb',
            name="check_decision_requests_choice",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'answered', 'skipped', 'withdrawn')", name="check_decision_requests_status"
        ),
        sa.CheckConstraint(
            "(status = 'pending' AND answers IS NULL AND responder IS NULL AND answered_via IS NULL "
            "AND closed_at IS NULL)"
            " OR (closed_at IS NOT NULL AND responder IS NOT NULL AND responder = user_id "
            "AND answered_via IS NOT NULL AND answered_via IN ('mcp', 'rest') AND ("
            "(status = 'answered' AND answers IS NOT NULL AND jsonb_typeof(answers) = 'object' "
            "AND answers ? 'choice' AND answers - 'choice' = '{}'::jsonb "
            "AND jsonb_typeof(answers->'choice') = 'string')"
            " OR (status = 'skipped' AND answers IS NOT NULL AND answers = '{}'::jsonb)"
            " OR (status = 'withdrawn' AND answers IS NULL)))",
            name="check_decision_requests_outcome",
        ),
    )
    op.create_index("idx_decision_requests_user_created", "decision_requests", ["user_id", "created_at", "id"])
    op.create_index(
        "idx_decision_requests_user_pending",
        "decision_requests",
        ["user_id", "created_at", "id"],
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "idx_decision_requests_closed",
        "decision_requests",
        ["closed_at", "id"],
        postgresql_where=sa.text("closed_at IS NOT NULL"),
    )

    # Every old writer supplies both agent columns. Preserve their FK and the old insert shape.
    op.add_column("agent_mcp_grants", sa.Column("resource_kind", sa.String(16), nullable=False, server_default="agent"))
    op.alter_column("agent_mcp_grants", "agent_id", nullable=True)
    op.alter_column("agent_mcp_grants", "public_id", nullable=True)
    op.create_check_constraint(
        "check_agent_mcp_grants_resource",
        "agent_mcp_grants",
        "resource_kind IN ('agent', 'inbox') AND "
        "((resource_kind = 'agent' AND agent_id IS NOT NULL AND public_id IS NOT NULL) OR "
        "(resource_kind = 'inbox' AND agent_id IS NULL AND public_id IS NULL))",
    )


def downgrade() -> None:
    raise IrreversibleMigration("Removing the inbox would discard external requests, answers and active OAuth grants.")
