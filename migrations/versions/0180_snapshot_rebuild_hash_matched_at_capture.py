"""Record the capture-time HistoryRebuilder fidelity verdict on each snapshot.

``llm_request_snapshots`` stored only ``messages_hash`` (the as-sent message
array) and let the read path re-derive fidelity by rebuilding the conversation
*as it exists now* and comparing hashes. That comparison is False for every
completed turn by construction (the conversation has advanced past the snapshot
boundary), so it cannot distinguish benign advancement from real
``HistoryRebuilder`` drift.

This column stores the verdict computed at capture time — when the canonical
rebuild and the as-sent history are defined to agree — so each snapshot is a
durable regression test of ``HistoryRebuilder`` against the real request:
``TRUE`` = the rebuild reproduced the sent history, ``FALSE`` = it did not
(real drift), ``NULL`` = no capture-time proof is available.

Revision ID: 0180_snapshot_rebuild_hash_matched_at_capture
Revises: 0179_reflection_config
Create Date: 2026-08-10
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0180_snapshot_rebuild_hash_matched_at_capture"
down_revision = "0179_reflection_config"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column(
        "llm_request_snapshots",
        sa.Column("rebuild_hash_matched_at_capture", sa.Boolean(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("llm_request_snapshots", "rebuild_hash_matched_at_capture")
