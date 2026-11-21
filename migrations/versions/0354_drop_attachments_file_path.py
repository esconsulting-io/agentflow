"""Drop ``attachments.file_path``.

Every attachment original lives in S3 under ``extra_metadata.s3_key``. Uploads wrote the request's temporary path or
an empty string into this column, and no read path uses it.

``backward_compatible = False``: the previous release's attachment insert names the column, which is ``NOT NULL``.

Revision ID: 0354_drop_attachments_file_path
Revises: 0353_strip_dead_tool_credential_keys
Create Date: 2026-11-21
"""

from alembic import op
import sqlalchemy as sa

revision = "0354_drop_attachments_file_path"
down_revision = "0353_strip_dead_tool_credential_keys"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(sa.text("ALTER TABLE attachments DROP COLUMN file_path"))


def downgrade() -> None:
    # Dropped values are not restored; every row gets an empty path.
    op.execute(sa.text("ALTER TABLE attachments ADD COLUMN file_path VARCHAR(1000) NOT NULL DEFAULT ''"))
    op.execute(sa.text("ALTER TABLE attachments ALTER COLUMN file_path DROP DEFAULT"))
