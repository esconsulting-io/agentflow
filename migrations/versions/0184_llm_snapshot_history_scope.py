"""Persist request-snapshot history scope outside generic provider params.

Delegated LLM calls receive a child-scoped history that the root conversation
rebuilder cannot reproduce later. Older snapshots marked that condition inside
``params``. Keep the scope as a queryable column and backfill the rows that
already carry the legacy marker. The column remains nullable so old outbox
payloads continue to apply safely during a rolling deployment; the read path
uses the legacy marker only when the new field is absent.

Revision ID: 0184_llm_snapshot_history_scope
Revises: 0183_remove_legacy_user_memory_snapshot_metadata
Create Date: 2026-08-16
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0184_llm_snapshot_history_scope"
down_revision = "0183_remove_legacy_user_memory_snapshot_metadata"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column(
        "llm_request_snapshots",
        sa.Column("history_scope", sa.Text(), nullable=True),
    )
    op.create_check_constraint(
        "llm_request_snapshots_history_scope_check",
        "llm_request_snapshots",
        "history_scope IS NULL OR history_scope IN ('conversation', 'delegated')",
    )
    op.execute(
        sa.text(
            """
            UPDATE llm_request_snapshots
            SET history_scope = 'delegated'
            WHERE history_scope IS NULL
              AND params->>'history_reconstruction' = 'scoped_unavailable'
            """
        )
    )


def downgrade() -> None:
    op.drop_constraint("llm_request_snapshots_history_scope_check", "llm_request_snapshots", type_="check")
    op.drop_column("llm_request_snapshots", "history_scope")
