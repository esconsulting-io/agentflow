"""Merge conversation sharing and prompt config migration heads.

Revision ID: 0072_merge_conversation_prompt_heads
Revises: 0071_conversation_origin_grants_refs, 0071_prompt_config_static_dynamic_split
Create Date: 2026-05-23
"""

revision = "0072_merge_conversation_prompt_heads"
down_revision = ("0071_conversation_origin_grants_refs", "0071_prompt_config_static_dynamic_split")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
