"""Fix tools table columns to match runtime expectations.

Revision ID: 030_fix_tools_columns
Revises: 029_remove_examples
Create Date: 2026-01-23

Aligns schema with runtime `ToolModel` + seeding scripts:
- Rename tools.metadata -> tools.extra_metadata
- Make tools.function_code nullable (system tools are code-based; source code isn't stored)
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "030_fix_tools_columns"
down_revision = "029_remove_examples"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Rename metadata -> extra_metadata if needed
    with op.batch_alter_table("tools") as batch_op:
        batch_op.alter_column("metadata", new_column_name="extra_metadata")

    # Allow NULL for system tools (no stored function code)
    op.alter_column(
        "tools",
        "function_code",
        existing_type=sa.Text(),
        nullable=True,
    )


def downgrade() -> None:
    # Revert NULLability
    op.alter_column(
        "tools",
        "function_code",
        existing_type=sa.Text(),
        nullable=False,
    )

    # Revert rename extra_metadata -> metadata
    with op.batch_alter_table("tools") as batch_op:
        batch_op.alter_column("extra_metadata", new_column_name="metadata")

