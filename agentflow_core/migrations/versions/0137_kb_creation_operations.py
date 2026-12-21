"""Add durable knowledge-base creation operations.

Revision ID: 0137_kb_creation_operations
Revises: 0134_collapse_artifact_canvas_display_mode
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0137_kb_creation_operations"
down_revision = "0136_mention_type_availability"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.create_table(
        "kb_creation_operations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", sa.String(255), nullable=False),
        sa.Column("target_kb_id", postgresql.UUID(as_uuid=True), nullable=False, unique=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("normalized_name", sa.String(255), nullable=False),
        sa.Column("source_type", sa.String(32), nullable=False),
        sa.Column("created_by_user_id", sa.String(255), nullable=False),
        sa.Column("idempotency_key", sa.String(255), nullable=False),
        sa.Column("request_fingerprint", sa.String(64), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="staging"),
        sa.Column("terminal_intent", sa.String(16), nullable=True),
        sa.Column("settings", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("runtime_context", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("retention_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dismissed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("tenant_id", "idempotency_key", name="uq_kb_creation_operation_idempotency"),
        sa.CheckConstraint(
            "status IN ('staging','queued','processing','validating','publishing','ready',"
            "'cleanup_pending','failed_clean','escalated','expired')",
            name="ck_kb_creation_operations_status",
        ),
        sa.CheckConstraint(
            "terminal_intent IS NULL OR terminal_intent IN ('failed','cancelled')",
            name="ck_kb_creation_operations_terminal_intent",
        ),
    )
    op.create_index(
        "idx_kb_creation_operations_feed",
        "kb_creation_operations",
        ["tenant_id", "dismissed_at", "updated_at"],
    )
    op.create_index(
        "uq_kb_creation_operations_active_name",
        "kb_creation_operations",
        ["tenant_id", "normalized_name"],
        unique=True,
        postgresql_where=sa.text("dismissed_at IS NULL AND status NOT IN ('ready', 'expired')"),
    )

    op.create_table(
        "kb_creation_attempts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "operation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("kb_creation_operations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="staging"),
        sa.Column("stage", sa.String(32), nullable=False, server_default="staging"),
        sa.Column("progress_percent", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("lease_token", sa.String(255), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("safe_error_category", sa.String(64), nullable=True),
        sa.Column("safe_error_message", sa.String(500), nullable=True),
        sa.Column("diagnostic_ref", sa.String(255), nullable=True),
        sa.Column("cleanup_retry_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("budget_counters", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("checkpoint", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("operation_id", "number", name="uq_kb_creation_attempt_number"),
        sa.CheckConstraint("progress_percent BETWEEN 0 AND 100", name="ck_kb_creation_attempt_progress"),
        sa.CheckConstraint(
            "status IN ('staging','queued','processing','validating','publishing','ready',"
            "'cleanup_pending','failed_clean','escalated','expired')",
            name="ck_kb_creation_attempt_status",
        ),
    )
    op.create_index(
        "idx_kb_creation_attempts_recovery",
        "kb_creation_attempts",
        ["status", "lease_expires_at", "heartbeat_at"],
    )

    op.create_table(
        "kb_creation_transitions",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "operation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("kb_creation_operations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "attempt_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("kb_creation_attempts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("from_status", sa.String(32), nullable=True),
        sa.Column("to_status", sa.String(32), nullable=False),
        sa.Column("actor_type", sa.String(16), nullable=False),
        sa.Column("actor_id", sa.String(255), nullable=True),
        sa.Column("correlation_id", sa.String(255), nullable=True),
        sa.Column("expected_version", sa.Integer(), nullable=True),
        sa.Column("result_version", sa.Integer(), nullable=False),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("outcome_code", sa.String(64), nullable=True),
        sa.Column("diagnostic_ref", sa.String(255), nullable=True),
        sa.Column("action_idempotency_key", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("idx_kb_creation_transitions_operation", "kb_creation_transitions", ["operation_id", "created_at"])
    op.create_index(
        "uq_kb_creation_transition_action_key",
        "kb_creation_transitions",
        ["operation_id", "action_idempotency_key"],
        unique=True,
        postgresql_where=sa.text("action_idempotency_key IS NOT NULL"),
    )

    op.create_table(
        "kb_creation_source_manifests",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "operation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("kb_creation_operations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source_type", sa.String(32), nullable=False),
        sa.Column("source_definition", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("object_key", sa.String(1000), nullable=True),
        sa.Column("checksum_sha256", sa.String(64), nullable=True),
        sa.Column("media_type", sa.String(255), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("finalized_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("size_bytes IS NULL OR size_bytes >= 0", name="ck_kb_creation_manifest_size"),
    )
    op.create_index("idx_kb_creation_manifests_operation", "kb_creation_source_manifests", ["operation_id"])

    op.create_table(
        "kb_creation_resource_ledger",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "operation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("kb_creation_operations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "attempt_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("kb_creation_attempts.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("resource_type", sa.String(32), nullable=False),
        sa.Column("resource_key", sa.String(1000), nullable=False),
        sa.Column("ownership", sa.String(16), nullable=False, server_default="generated"),
        sa.Column("status", sa.String(32), nullable=False, server_default="intended"),
        sa.Column("cleanup_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error_category", sa.String(64), nullable=True),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("operation_id", "resource_type", "resource_key", name="uq_kb_creation_resource"),
        sa.CheckConstraint("ownership IN ('input','generated')", name="ck_kb_creation_resource_ownership"),
        sa.CheckConstraint(
            "status IN ('intended','present','cleanup_pending','deleted','absent','failed')",
            name="ck_kb_creation_resource_status",
        ),
    )
    op.create_index("idx_kb_creation_resource_cleanup", "kb_creation_resource_ledger", ["status", "updated_at"])


def downgrade() -> None:
    op.drop_table("kb_creation_resource_ledger")
    op.drop_table("kb_creation_source_manifests")
    op.drop_table("kb_creation_transitions")
    op.drop_table("kb_creation_attempts")
    op.drop_table("kb_creation_operations")
