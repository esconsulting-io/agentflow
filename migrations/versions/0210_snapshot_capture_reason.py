"""Replace the snapshot's capture verdict boolean with an explicit reason.

``rebuild_hash_matched_at_capture`` was a tri-state: ``TRUE`` reproduced,
``FALSE`` drift, ``NULL`` "no verdict". That ``NULL`` covered five unrelated
situations — a delegated call, a provider-managed continuation, a checkpointed
window, a mid-turn dispatch, and a capture-time rebuild that raised or timed
out. Four of those are expected and one means the rebuilder is faulting, so an
operator reading a column of NULLs could not tell whether anything was wrong.

``capture_reason`` records which one applied, so the actionable absence
(``rebuild_error``) is distinguishable from the expected ones. The two
verdict-bearing values (``verified`` / ``mismatch``) carry exactly what the
boolean did, and the read path derives snapshot fidelity from them unchanged.

Existing rows are migrated on their boolean: TRUE -> 'verified',
FALSE -> 'mismatch', NULL stays NULL (a legacy row whose reason was never
recorded, which still reads back as no capture-time proof).

Revision ID: 0210_snapshot_capture_reason
Revises: 0209_remove_max_conversation_messages
Create Date: 2026-08-24
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0210_snapshot_capture_reason"
down_revision = "0209_remove_max_conversation_messages"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column(
        "llm_request_snapshots",
        sa.Column("capture_reason", sa.Text(), nullable=True),
    )
    op.execute(
        """
        UPDATE llm_request_snapshots
           SET capture_reason = CASE
                WHEN rebuild_hash_matched_at_capture IS TRUE THEN 'verified'
                WHEN rebuild_hash_matched_at_capture IS FALSE THEN 'mismatch'
                ELSE NULL
            END
        WHERE rebuild_hash_matched_at_capture IS NOT NULL
        """
    )
    op.drop_column("llm_request_snapshots", "rebuild_hash_matched_at_capture")


def downgrade() -> None:
    op.add_column(
        "llm_request_snapshots",
        sa.Column("rebuild_hash_matched_at_capture", sa.Boolean(), nullable=True),
    )
    op.execute(
        """
        UPDATE llm_request_snapshots
           SET rebuild_hash_matched_at_capture = CASE
                WHEN capture_reason = 'verified' THEN TRUE
                WHEN capture_reason = 'mismatch' THEN FALSE
                ELSE NULL
            END
        WHERE capture_reason IS NOT NULL
        """
    )
    op.drop_column("llm_request_snapshots", "capture_reason")
