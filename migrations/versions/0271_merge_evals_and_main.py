"""Join eval tool behavior and main's prompt ownership migrations.

Both parent histories retain their own schema and data changes. This revision
only restores a single upgrade target and does not rewrite evaluation results.
"""

revision = "0271_merge_evals_and_main"
down_revision = ("0270_evaluation_tool_mocks", "0260_prompt_block_owner_scope")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
