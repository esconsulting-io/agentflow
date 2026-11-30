"""Admit exact scoped wiki revision receipts to the shared citation allocator."""

from alembic import op
import sqlalchemy as sa

revision = "0414_wiki_citation_handles"
down_revision = "0413_foreground_approval_checkpoint"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    connection = op.get_bind()
    previous_timeout = connection.scalar(sa.text("SHOW lock_timeout"))
    # Release the short ACCESS EXCLUSIVE replacement lock before the full
    # validation scan. Repeating after an interrupted validation is safe.
    with op.get_context().autocommit_block():
        try:
            connection.execute(sa.text("SELECT set_config('lock_timeout','5s',false)"))
            op.execute("""ALTER TABLE conversation_citation_handles
                DROP CONSTRAINT check_conversation_citation_handles_citation_type,
                ADD CONSTRAINT check_conversation_citation_handles_citation_type
                CHECK (citation_type IN ('kb', 'web', 'file', 'kb_document', 'wiki')) NOT VALID""")
            op.execute(
                "ALTER TABLE conversation_citation_handles "
                "VALIDATE CONSTRAINT check_conversation_citation_handles_citation_type"
            )
        finally:
            connection.execute(
                sa.text("SELECT set_config('lock_timeout',:previous,false)"), {"previous": previous_timeout}
            )


def downgrade() -> None:
    raise RuntimeError("Retain page citation identities; roll back application code without deleting source evidence")
