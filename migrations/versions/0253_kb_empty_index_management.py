"""Keep published knowledge bases manageable when their source index becomes empty.

Revision ID: 0253_kb_empty_index_management
Revises: 0252_kb_source_file_custody

No inactive legacy row is inferred to have been published. The publication
transaction records this state only when an active index becomes empty.
"""

from alembic import op
import sqlalchemy as sa

revision = "0253_kb_empty_index_management"
down_revision = "0252_kb_source_file_custody"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column(
        "knowledge_bases",
        sa.Column("source_index_empty", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.create_check_constraint(
        "ck_knowledge_bases_empty_index_inactive", "knowledge_bases", "NOT (source_index_empty AND is_active)"
    )


def downgrade() -> None:
    op.execute("LOCK TABLE knowledge_bases IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM knowledge_bases WHERE source_index_empty)")):
        raise RuntimeError("Preserve empty knowledge-base recovery; cannot downgrade while empty indices are managed")
    op.drop_constraint("ck_knowledge_bases_empty_index_inactive", "knowledge_bases", type_="check")
    op.drop_column("knowledge_bases", "source_index_empty")
