"""Join published Connections and qualified continuation migrations without rewriting either history.

Revision ID: 0433_shared_connections_merge
Revises: 0394_connections, 0432_evaluation_cursor_index
"""

revision = "0433_shared_connections_merge"
down_revision = ("0394_connections", "0432_evaluation_cursor_index")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
