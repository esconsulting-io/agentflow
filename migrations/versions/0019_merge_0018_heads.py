"""Merge 0018 heads after prompt config and KB document attribution changes.

Revision ID: 0019_merge_0018_heads
Revises: 0018_kb_documents_uploaded_by, 0018_prompt_configs
Create Date: 2026-04-10
"""

revision = "0019_merge_0018_heads"
down_revision = ("0018_kb_documents_uploaded_by", "0018_prompt_configs")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
