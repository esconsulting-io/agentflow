"""Key in-flight execution request rows by conversation-scoped id.

Tool and sub-agent request rows used the provider's tool-call id as their primary key, and providers repeat those
ids across conversations, so a later conversation's rows were rejected. New rows are keyed by
``framework.services.execution_contract.build_execution_part_id`` (conversation id + call id). Background jobs,
cancellations, and approvals find their row through that id, so a request row that is still queued or running when
this deploys is re-keyed the same way. Settled rows keep their ids: nothing addresses them by call id again, and their
response rows stay ``<request id>__response``.

Revision ID: 0275_conversation_scoped_execution_part_ids
Revises: 0274_agent_run_conversation_origin
Create Date: 2026-09-26
"""

from __future__ import annotations

from alembic import op

revision = "0275_conversation_scoped_execution_part_ids"
down_revision = "0274_agent_run_conversation_origin"
branch_labels = None
depends_on = None
backward_compatible = False

# Must stay byte-for-byte equal to build_execution_part_id.
_SCOPED_ID_SQL = "'xp_' || left(encode(sha256(convert_to(conversation_id || E'\\n' || call_id, 'UTF8')), 'hex'), 32)"
_PENDING_REQUEST_ROWS_SQL = (
    "part_type IN ('tool_request', 'sub_agent_request') AND status IN ('queued', 'running') AND call_id IS NOT NULL"
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        f"UPDATE conversation_parts SET id = {_SCOPED_ID_SQL} WHERE {_PENDING_REQUEST_ROWS_SQL} AND id = call_id"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        f"UPDATE conversation_parts SET id = call_id WHERE {_PENDING_REQUEST_ROWS_SQL} AND id = {_SCOPED_ID_SQL}"
    )
