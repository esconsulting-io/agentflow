"""Normalize empty conversation_part error_info values.

Revision ID: 0069_normalize_cp_error_info
Revises: 0068_cached_results_tenant_id
"""

from alembic import op
import sqlalchemy as sa

revision = "0069_normalize_cp_error_info"
down_revision = "0068_cached_results_tenant_id"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE conversation_parts
            SET error_info = NULL
            WHERE error_info IS NOT NULL
              AND error_info::jsonb IN ('null'::jsonb, '{}'::jsonb)
            """
        )
    )


def downgrade() -> None:
    # This is a lossless normalization for semantically-empty values; there is
    # no useful distinction to restore between SQL NULL, JSON null, and {}.
    pass
