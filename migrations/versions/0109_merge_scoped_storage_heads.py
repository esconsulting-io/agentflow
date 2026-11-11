"""Merge scoped storage and memory archival migration heads.

Revision ID: 0109_merge_scoped_storage_heads
Revises: 0106_scoped_storage_primitives, 0108_memory_archival_embedding
Create Date: 2026-06-30 18:40:00.000000
"""

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "0109_merge_scoped_storage_heads"
down_revision: str | tuple[str, str] = (
    "0106_scoped_storage_primitives",
    "0108_memory_archival_embedding",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
backward_compatible = True


def upgrade() -> None:
    """Merge migration branches."""


def downgrade() -> None:
    """Unmerge migration branches."""
