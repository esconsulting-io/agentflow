"""Fence opaque runtime snapshots with atomic session generations.

Revision ID: 0197_opaque_runtime_session_generations
Revises: 0196_budget_ledger_indexes
Create Date: 2026-08-17
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0197_opaque_runtime_session_generations"
down_revision = "0196_budget_ledger_indexes"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "runtime_session_generations",
        sa.Column("principal_key", sa.Text(), nullable=False),
        sa.Column("session_family", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("generation > 0", name="runtime_session_generations_generation_positive"),
        sa.PrimaryKeyConstraint("principal_key", "session_family"),
    )
    op.create_index(
        "runtime_session_generations_expiry_idx",
        "runtime_session_generations",
        ["expires_at", "principal_key", "session_family"],
    )
    op.create_table(
        "runtime_session_snapshots",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("principal_key", sa.Text(), nullable=False),
        sa.Column("session_family", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("context_digest", sa.Text(), nullable=False),
        sa.Column("context_document", postgresql.JSONB(), nullable=False),
        # Scoped-policy binding: the same row is the runtime policy snapshot.
        sa.Column("tenant_name", sa.Text(), nullable=False),
        sa.Column("principal_id", sa.Text(), nullable=False),
        sa.Column("principal_type", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("canonical_partition_key", sa.Text(), nullable=False),
        sa.Column("policy_revision", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("policy_digest", sa.Text(), nullable=False),
        sa.Column("scope_path", postgresql.JSONB(), nullable=False),
        sa.Column("resource_keys", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("generation > 0", name="runtime_session_snapshots_generation_positive"),
        sa.CheckConstraint(
            "principal_type IN ('user', 'machine')",
            name="check_runtime_session_snapshots_principal_type",
        ),
        sa.CheckConstraint("jsonb_typeof(scope_path) = 'array'", name="check_runtime_session_snapshots_path_array"),
        sa.CheckConstraint(
            "jsonb_typeof(resource_keys) = 'array'",
            name="check_runtime_session_snapshots_resource_keys_array",
        ),
        sa.CheckConstraint("length(context_digest) = 64", name="runtime_session_snapshots_digest_length"),
        sa.CheckConstraint(
            "jsonb_typeof(context_document) = 'object'",
            name="runtime_session_snapshots_context_object",
        ),
        sa.ForeignKeyConstraint(
            ["principal_key", "session_family"],
            ["runtime_session_generations.principal_key", "runtime_session_generations.session_family"],
            name="runtime_session_snapshots_generation_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "principal_key",
            "session_family",
            "generation",
            name="runtime_session_snapshots_generation_unique",
        ),
    )
    op.create_index(
        "runtime_session_snapshots_expiry_idx",
        "runtime_session_snapshots",
        ["expires_at", "id"],
    )
    op.create_index(
        "runtime_session_snapshots_active_partition_idx",
        "runtime_session_snapshots",
        ["canonical_partition_key", "expires_at"],
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.create_index(
        "runtime_session_snapshots_generation_idx",
        "runtime_session_snapshots",
        ["principal_key", "session_family", "generation", "expires_at"],
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.create_table(
        "runtime_session_scope_members",
        sa.Column("snapshot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("scope_type", sa.Text(), nullable=False),
        sa.Column("scope_id", sa.Text(), nullable=False),
        sa.CheckConstraint("position >= 0", name="runtime_session_scope_members_position_nonnegative"),
        sa.ForeignKeyConstraint(
            ["snapshot_id"],
            ["runtime_session_snapshots.id"],
            name="runtime_session_scope_members_snapshot_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("snapshot_id", "position"),
    )
    op.create_index(
        "runtime_session_scope_members_lookup_idx",
        "runtime_session_scope_members",
        ["provider", "scope_type", "scope_id", "snapshot_id"],
    )


def downgrade() -> None:
    op.drop_index("runtime_session_scope_members_lookup_idx", table_name="runtime_session_scope_members")
    op.drop_table("runtime_session_scope_members")
    op.drop_index("runtime_session_snapshots_generation_idx", table_name="runtime_session_snapshots")
    op.drop_index("runtime_session_snapshots_active_partition_idx", table_name="runtime_session_snapshots")
    op.drop_index("runtime_session_snapshots_expiry_idx", table_name="runtime_session_snapshots")
    op.drop_table("runtime_session_snapshots")
    op.drop_index("runtime_session_generations_expiry_idx", table_name="runtime_session_generations")
    op.drop_table("runtime_session_generations")
