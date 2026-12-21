"""Remove enableRetrieval from persisted user settings.

Revision ID: 0049_remove_enable_retrieval_user_setting
Revises: 0048_drop_agent_enable_retrieval
Create Date: 2026-05-02
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0049_remove_enable_retrieval_user_setting"
down_revision = "0048_drop_agent_enable_retrieval"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE user_settings
            SET settings = settings #- '{capabilities,enableRetrieval}'
            WHERE (settings #> '{capabilities}') ? 'enableRetrieval';
            """
        )
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE user_settings
            SET settings = jsonb_set(settings, '{capabilities,enableRetrieval}', 'false'::jsonb, true)
            WHERE settings ? 'capabilities';
            """
        )
    )
