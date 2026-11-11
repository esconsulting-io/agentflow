"""Merge 0086 migration heads.

Revision ID: 0087_merge_0086_heads
Revises: 0086_mcp_servers, 0086_tool_metadata_object_contract
Create Date: 2026-06-07 12:00:00.000000
"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0087_merge_0086_heads"
down_revision: str | tuple[str, str] = (
    "0086_mcp_servers",
    "0086_tool_metadata_object_contract",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
backward_compatible = True


def upgrade() -> None:
    """Merge migration branches."""


def downgrade() -> None:
    """Unmerge migration branches."""
