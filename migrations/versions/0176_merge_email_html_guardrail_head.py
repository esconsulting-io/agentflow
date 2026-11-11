"""Merge the email HTML guardrail and prompt migration heads.

Revision ID: 0176_merge_email_html_guardrail_head
Revises: 0175_rename_artifact_authoring_skill, 0172_email_html_compatibility_guardrail
"""

from __future__ import annotations

revision = "0176_merge_email_html_guardrail_head"
down_revision = ("0175_rename_artifact_authoring_skill", "0172_email_html_compatibility_guardrail")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
