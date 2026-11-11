"""Require source-object keys on new knowledge-base document chunks.

Revision ID: 0133_require_kb_source_object_keys
Revises: 0132_prompt_authority_imports
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0133_require_kb_source_object_keys"
down_revision = "0132_prompt_authority_imports"
branch_labels = None
depends_on = None
backward_compatible = False

CONSTRAINT_NAME = "ck_kb_documents_source_object_key"


def upgrade() -> None:
    # Existing tenants may contain pre-source-snapshot rows. NOT VALID preserves
    # those rows while enforcing the invariant on every INSERT/UPDATE from the
    # immediately previous application version onward. Operators audit and
    # repair legacy documents before a later migration validates the constraint.
    op.execute(
        sa.text(
            f"""
            ALTER TABLE kb_documents
            ADD CONSTRAINT {CONSTRAINT_NAME}
            CHECK (s3_key IS NOT NULL AND s3_key <> '' AND btrim(s3_key) = s3_key)
            NOT VALID
            """
        )
    )


def downgrade() -> None:
    op.drop_constraint(CONSTRAINT_NAME, "kb_documents", type_="check")
