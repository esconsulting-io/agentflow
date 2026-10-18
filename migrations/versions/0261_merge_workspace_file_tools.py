"""Join file-tool retirement with the current tenant migration lineage.

Revision ID: 0261_merge_workspace_file_tools
Revises: 0260_prompt_block_owner_scope, 0251_retire_workspace_file_tools
"""

revision = "0261_merge_workspace_file_tools"
down_revision = ("0260_prompt_block_owner_scope", "0251_retire_workspace_file_tools")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
