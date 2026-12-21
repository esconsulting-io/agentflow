"""Retain explicit client-request Stop fences and actual server-root producer admissions."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0317_client_request_cancellation"
down_revision = "0316_child_artifact_drafts"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.create_table(
        "client_request_cancellation_fences",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("tenant_id", sa.String(255), nullable=False),
        sa.Column("user_id", sa.String(255), nullable=False),
        sa.Column("scope_partition_key", sa.Text(), nullable=True),
        sa.Column("client_call_id", sa.String(255), nullable=False),
        sa.Column("authorization_scope_key", sa.String(96), nullable=False),
        sa.Column("authorization_scope_path", JSONB(), nullable=False),
        sa.Column("stop_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("stop_requested_by_user_id", sa.String(255), nullable=True),
        sa.Column("stop_authority", sa.String(32), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "tenant_id <> '' AND tenant_id = btrim(tenant_id) "
            "AND user_id <> '' AND user_id = btrim(user_id) "
            "AND client_call_id <> '' AND client_call_id = btrim(client_call_id) "
            "AND (scope_partition_key IS NULL "
            "OR (scope_partition_key <> '' AND scope_partition_key = btrim(scope_partition_key)))",
            name="ck_client_request_fence_exact_scope",
        ),
        sa.CheckConstraint(
            "authorization_scope_key <> '' AND authorization_scope_key = btrim(authorization_scope_key) "
            "AND jsonb_typeof(authorization_scope_path) = 'array'",
            name="ck_client_request_fence_authorization_scope",
        ),
        sa.CheckConstraint(
            "(stop_requested_at IS NULL AND stop_requested_by_user_id IS NULL AND stop_authority IS NULL) OR "
            "(stop_requested_at IS NOT NULL AND stop_requested_by_user_id IS NOT NULL "
            "AND stop_authority IN ('owner', 'tenant_admin') "
            "AND (stop_authority = 'tenant_admin' OR stop_requested_by_user_id = user_id))",
            name="ck_client_request_fence_stop_authority",
        ),
    )
    op.create_index(
        "uq_client_request_cancellation_scope",
        "client_request_cancellation_fences",
        [
            "tenant_id",
            "user_id",
            sa.text("COALESCE(scope_partition_key, '')"),
            "authorization_scope_key",
            "client_call_id",
        ],
        unique=True,
    )
    op.create_table(
        "client_request_execution_admissions",
        sa.Column("id", sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("fence_id", sa.String(64), sa.ForeignKey("client_request_cancellation_fences.id"), nullable=False),
        # These immutable coordinates deliberately survive conversation/run
        # deletion. A missing lifecycle row is unavailable proof, never zero work.
        sa.Column("conversation_id", sa.String(255), nullable=False),
        sa.Column("root_call_id", sa.String(255), nullable=False),
        sa.Column("agent_id", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("execution_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("drained_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("stop_job_id", sa.String(255), nullable=True),
        sa.Column("stop_confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("fence_id", "root_call_id", name="uq_client_request_admission_root"),
        sa.CheckConstraint(
            "conversation_id <> '' AND conversation_id = btrim(conversation_id) "
            "AND root_call_id <> '' AND root_call_id = btrim(root_call_id) "
            "AND agent_id <> '' AND agent_id = btrim(agent_id)",
            name="ck_client_request_admission_exact_coordinates",
        ),
        sa.CheckConstraint(
            "stop_confirmed_at IS NULL OR "
            "(drained_at IS NOT NULL AND (execution_started_at IS NULL OR stop_job_id IS NOT NULL))",
            name="ck_client_request_admission_stop_proof",
        ),
    )
    op.create_index(
        "idx_client_request_admissions_pending_stop",
        "client_request_execution_admissions",
        ["fence_id", "created_at", "id"],
        postgresql_where=sa.text("stop_confirmed_at IS NULL"),
    )


def downgrade() -> None:
    raise RuntimeError(
        "Client-request Stop fences and unfinished delivery evidence must survive application rollback; "
        "removing this schema requires a separately reviewed data-retention migration."
    )
