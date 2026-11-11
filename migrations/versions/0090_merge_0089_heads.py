"""Merge 0089 migration heads.

Revision ID: 0090_merge_0089_heads
Revises: 0089_mcp_server_icons, 0089_skill_artifact_enablement
Create Date: 2026-06-08 14:34:00.000000
"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0090_merge_0089_heads"
down_revision: str | tuple[str, str] = (
    "0089_mcp_server_icons",
    "0089_skill_artifact_enablement",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
backward_compatible = True


def upgrade() -> None:
    """Merge migration branches."""


def downgrade() -> None:
    """Unmerge migration branches."""
