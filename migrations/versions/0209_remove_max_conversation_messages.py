"""Remove the retired message-count retention setting from agent rows.

Revision ID: 0209_remove_max_conversation_messages
Revises: 0208_tenant_month_spend_counter
Create Date: 2026-08-22

The runtime retention trigger is window-based. The old count is no longer read
or written, so keeping it in the agent row would leave a misleading
configuration contract behind. This destructive revision requires the
strict-maintenance procedure documented in docs/deployment.md.

Ordering. This revision was authored against 0202 but the branch merges after
the tenant-month spend counter stack, whose chain ends at
``0208_tenant_month_spend_counter``; it is renumbered onto that tip so the
migration graph keeps a single head.
"""

from __future__ import annotations

from alembic import op

revision = "0209_remove_max_conversation_messages"
down_revision = "0208_tenant_month_spend_counter"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.drop_column("agents", "max_conversation_messages")


def downgrade() -> None:
    raise RuntimeError(
        "Cannot restore agents.max_conversation_messages after its values were dropped; restore a database backup"
    )
