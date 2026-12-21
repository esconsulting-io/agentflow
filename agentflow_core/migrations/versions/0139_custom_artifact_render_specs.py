"""Persist tenant-authored artifact render specifications.

Revision ID: 0139_custom_artifact_render_specs
Revises: 0138_artifact_availability_assignment_authority
Create Date: 2026-07-16
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0139_custom_artifact_render_specs"
down_revision = "0138_artifact_availability_assignment_authority"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column("artifacts", sa.Column("render_spec", postgresql.JSONB(), nullable=True))
    op.add_column("artifacts", sa.Column("example_content", postgresql.JSONB(), nullable=True))
    op.create_check_constraint(
        "ck_artifacts_render_spec_example_pair",
        "artifacts",
        "(render_spec IS NULL) = (example_content IS NULL)",
    )
    op.create_check_constraint(
        "ck_artifacts_render_spec_no_streaming",
        "artifacts",
        "render_spec IS NULL OR supports_streaming = false",
    )
    # Legacy Vue drafts cannot be mapped safely to the declarative contract.
    op.execute(
        """
        WITH retired AS (
            UPDATE artifact_instances
            SET content = '{}'::jsonb,
                state = jsonb_build_object(
                'discarded', true,
                'discarded_at', CURRENT_TIMESTAMP
            ),
                updated_at = CURRENT_TIMESTAMP
            WHERE artifact_type = 'draft_artifact_renderer'
              AND content ? 'component_source'
            RETURNING id
        )
        UPDATE conversation_markers AS marker
        SET state = 'resolved',
            resolved_at = CURRENT_TIMESTAMP,
            updated_at = CURRENT_TIMESTAMP
        WHERE marker.kind = 'needs_review'
          AND marker.state = 'active'
          AND marker.source_type = 'artifact'
          AND marker.source_id IN (SELECT id FROM retired)
        """
    )


def downgrade() -> None:
    # Retired legacy draft state is intentionally not reconstructed.
    op.drop_constraint("ck_artifacts_render_spec_no_streaming", "artifacts", type_="check")
    op.drop_constraint("ck_artifacts_render_spec_example_pair", "artifacts", type_="check")
    op.drop_column("artifacts", "example_content")
    op.drop_column("artifacts", "render_spec")
