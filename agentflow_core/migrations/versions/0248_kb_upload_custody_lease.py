"""Add durable upload custody leases to KB creation resources.

Revision ID: 0248_kb_upload_custody_lease
Revises: 0247_merge_kb_topic_heads
Create Date: 2026-09-16
"""

from __future__ import annotations

import os

from alembic import op
import sqlalchemy as sa

revision = "0248_kb_upload_custody_lease"
down_revision = "0247_merge_kb_topic_heads"
branch_labels = None
depends_on = None
backward_compatible = False

_STATUS_CONSTRAINT = "ck_kb_creation_resource_status"
_STATUS_WITH_UPLOAD = "status IN ('intended','uploading','present','cleanup_pending','deleted','absent','failed')"
_STATUS_WITHOUT_UPLOAD = "status IN ('intended','present','cleanup_pending','deleted','absent','failed')"


def _validate_status_constraint() -> None:
    op.execute(f"ALTER TABLE kb_creation_resource_ledger VALIDATE CONSTRAINT {_STATUS_CONSTRAINT}")


def _replace_status_constraint(
    expression: str,
    *,
    commit_before_validate: bool = False,
    validate: bool = True,
) -> None:
    def replace() -> None:
        op.execute(
            f"ALTER TABLE kb_creation_resource_ledger "
            f"DROP CONSTRAINT {_STATUS_CONSTRAINT}, "
            f"ADD CONSTRAINT {_STATUS_CONSTRAINT} CHECK ({expression}) NOT VALID"
        )

    if not commit_before_validate:
        replace()
        if validate:
            _validate_status_constraint()
        return

    # The combined DROP/ADD is atomic, and autocommit releases its brief
    # ACCESS EXCLUSIVE lock before the historical validation scan begins.
    # Column additions use IF NOT EXISTS so an interrupted validation can be
    # retried while Alembic still records the predecessor revision.
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        op.execute("SET statement_timeout = '30s'")
        try:
            replace()
            _validate_status_constraint()
        finally:
            op.execute("SET lock_timeout = DEFAULT")
            op.execute("SET statement_timeout = DEFAULT")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("ALTER TABLE kb_creation_resource_ledger ADD COLUMN IF NOT EXISTS upload_lease_token VARCHAR(64) NULL")
    op.execute(
        "ALTER TABLE kb_creation_resource_ledger "
        "ADD COLUMN IF NOT EXISTS upload_lease_expires_at TIMESTAMP WITH TIME ZONE NULL"
    )
    _replace_status_constraint(_STATUS_WITH_UPLOAD, commit_before_validate=True)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("LOCK TABLE kb_creation_resource_ledger IN ACCESS EXCLUSIVE MODE")
    protected_rows = (
        op.get_bind()
        .execute(
            sa.text(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM kb_creation_resource_ledger
                    WHERE status = 'uploading'
                       OR upload_lease_token IS NOT NULL
                       OR upload_lease_expires_at IS NOT NULL
                )
                """
            )
        )
        .scalar_one()
    )
    if protected_rows and os.environ.get("ALLOW_DESTRUCTIVE_KB_UPLOAD_CUSTODY_DOWNGRADE") != "1":
        raise RuntimeError(
            "refusing to discard active knowledge-base upload custody; "
            "set ALLOW_DESTRUCTIVE_KB_UPLOAD_CUSTODY_DOWNGRADE=1 only for an approved destructive rollback"
        )
    op.execute("UPDATE kb_creation_resource_ledger SET status = 'cleanup_pending' WHERE status = 'uploading'")
    # NOT VALID still enforces the narrower status set for new writes. Commit
    # that fence before scanning historical rows so uploads cannot race the
    # column removal and the exclusive lock is not held during validation.
    _replace_status_constraint(_STATUS_WITHOUT_UPLOAD, validate=False)
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        op.execute("SET statement_timeout = '30s'")
        try:
            _validate_status_constraint()
        finally:
            op.execute("SET lock_timeout = DEFAULT")
            op.execute("SET statement_timeout = DEFAULT")
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.drop_column("kb_creation_resource_ledger", "upload_lease_expires_at")
    op.drop_column("kb_creation_resource_ledger", "upload_lease_token")
    op.execute("SET LOCAL lock_timeout = DEFAULT")
    op.execute("SET LOCAL statement_timeout = DEFAULT")
