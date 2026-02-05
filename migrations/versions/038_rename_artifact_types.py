"""rename_artifact_types

Revision ID: 8f16f18398e7
Revises: 037_make_attachment_conversation_nullable
Create Date: 2026-02-05 11:11:58.004704

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '8f16f18398e7'
down_revision = '037_make_attachment_conversation_nullable'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Hard switch: rename stored artifact_type values so existing artifacts continue to render.
    op.execute(
        sa.text(
            "UPDATE artifacts SET artifact_type = 'draft_email' "
            "WHERE artifact_type = 'email_draft'"
        )
    )
    op.execute(
        sa.text(
            "UPDATE artifacts SET artifact_type = 'draft_meeting_invite' "
            "WHERE artifact_type = 'meeting_scheduler'"
        )
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE artifacts SET artifact_type = 'email_draft' "
            "WHERE artifact_type = 'draft_email'"
        )
    )
    op.execute(
        sa.text(
            "UPDATE artifacts SET artifact_type = 'meeting_scheduler' "
            "WHERE artifact_type = 'draft_meeting_invite'"
        )
    )

