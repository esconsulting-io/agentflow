"""Classify execution outcomes without reading large response payloads per report.

The partial index stores only explicit executed=false responses. Reporting can
test membership without detoasting every successful tool or sub-agent result.
"""

from alembic import op
import sqlalchemy as sa

revision = "0449_unexecuted_response_index"
down_revision = "0448_tenant_icon_assets"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    with op.get_context().autocommit_block():
        valid = (
            op.get_bind()
            .execute(
                sa.text("""
            SELECT indisvalid FROM pg_index
            WHERE indexrelid = to_regclass('idx_cp_unexecuted_response')
        """)
            )
            .scalar_one_or_none()
        )
        if valid is True:
            return
        if valid is False:
            op.execute("DROP INDEX CONCURRENTLY idx_cp_unexecuted_response")
        op.execute("""
            CREATE INDEX CONCURRENTLY idx_cp_unexecuted_response
            ON conversation_parts (id)
            WHERE output_data->>'executed' = 'false'
        """)


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY idx_cp_unexecuted_response")
