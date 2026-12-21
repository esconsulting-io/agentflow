"""Merge GPT-5.2 settings and prompt-block migration heads.

Revision ID: 0051_merge_gpt52_prompt_heads
Revises: 0046_legacy_gpt52_settings, 0050_conversation_attention_review
Create Date: 2026-05-02
"""

revision = "0051_merge_gpt52_prompt_heads"
down_revision = ("0046_legacy_gpt52_settings", "0050_conversation_attention_review")
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
