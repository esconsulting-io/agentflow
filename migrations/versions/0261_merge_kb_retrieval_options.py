"""Join agent KB retrieval preferences with current tenant schema history.

Both parent histories are preserved. This revision only joins the graph;
upgrade and downgrade do not alter schema or stored preferences.
"""

revision = "0261_merge_kb_retrieval_options"
down_revision = ("0259_kb_retrieval_options", "0260_prompt_block_owner_scope")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
