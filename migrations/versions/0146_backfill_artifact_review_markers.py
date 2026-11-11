"""Backfill the artifact review-marker contract.

Revision ID: 0146_backfill_artifact_review_markers
Revises: 0145_knowledge_base_availability
"""

from alembic import op

revision = "0146_backfill_artifact_review_markers"
down_revision = "0145_knowledge_base_availability"
branch_labels = None
depends_on = None
backward_compatible = False

_MARKER_PREFIX = "cm_needs_review_backfill_"


def upgrade() -> None:
    op.execute(
        """
        UPDATE conversation_markers AS marker
           SET state = 'resolved',
               updated_at = CURRENT_TIMESTAMP AT TIME ZONE 'UTC',
               resolved_at = CURRENT_TIMESTAMP AT TIME ZONE 'UTC'
          FROM artifact_instances AS instance
          JOIN artifacts AS artifact ON artifact.name = instance.artifact_type
          CROSS JOIN LATERAL (
              SELECT
                  EXISTS (
                      SELECT 1
                      FROM jsonb_array_elements_text(artifact.review_resolves_on) AS resolver(action_name)
                      WHERE instance.state->resolver.action_name = 'true'::jsonb
                  )
                  OR EXISTS (
                      SELECT 1
                      FROM conversation_parts AS part
                      WHERE part.conversation_id = instance.conversation_id
                        AND part.part_type = 'system_event'
                        AND part.replaced_at IS NULL
                        AND part.extra_metadata->>'trigger_type' = 'artifact_action'
                        AND part.extra_metadata->>'artifact_id' = instance.id
                        AND artifact.review_resolves_on ? (part.extra_metadata->>'artifact_action')
                        AND part.started_at >= instance.updated_at AT TIME ZONE 'UTC'
                  ) AS is_resolved
          ) AS review
         WHERE marker.kind = 'needs_review'
           AND marker.state = 'active'
           AND marker.source_type = 'artifact'
           AND marker.source_id = instance.id
           AND (
               artifact.is_active = false
               OR artifact.requires_review = false
               OR COALESCE(instance.state->>'stream_status', 'complete') IN ('error', 'cancelled')
               OR (
                   COALESCE(instance.state->>'stream_status', 'complete')
                       NOT IN ('in_progress', 'executing')
                   AND review.is_resolved
               )
           )
        """
    )
    op.execute(
        f"""
        INSERT INTO conversation_markers (
            id,
            conversation_id,
            kind,
            state,
            source_type,
            source_id,
            severity,
            value,
            created_at,
            updated_at,
            resolved_at
        )
        SELECT
            '{_MARKER_PREFIX}' || left(
                replace(
                    uuid_generate_v5(
                        uuid_ns_url(),
                        instance.conversation_id || ':needs_review:' || instance.id
                    )::text,
                    '-',
                    ''
                ),
                24
            ),
            instance.conversation_id,
            'needs_review',
            CASE WHEN review.is_resolved THEN 'resolved' ELSE 'active' END,
            'artifact',
            instance.id,
            'warning',
            jsonb_build_object(
                'artifact_type', instance.artifact_type,
                'label', artifact.label,
                'reason', 'Review this ' || lower(artifact.label) || ' before using it.',
                'review_resolves_on', artifact.review_resolves_on
            ),
            COALESCE(instance.created_at AT TIME ZONE 'UTC', CURRENT_TIMESTAMP AT TIME ZONE 'UTC'),
            COALESCE(instance.updated_at AT TIME ZONE 'UTC', CURRENT_TIMESTAMP AT TIME ZONE 'UTC'),
            CASE
                WHEN review.is_resolved
                THEN COALESCE(instance.updated_at AT TIME ZONE 'UTC', CURRENT_TIMESTAMP AT TIME ZONE 'UTC')
                ELSE NULL
            END
        FROM artifact_instances AS instance
        JOIN artifacts AS artifact ON artifact.name = instance.artifact_type
        CROSS JOIN LATERAL (
            SELECT
                EXISTS (
                    SELECT 1
                    FROM jsonb_array_elements_text(artifact.review_resolves_on) AS resolver(action_name)
                    WHERE instance.state->resolver.action_name = 'true'::jsonb
                )
                OR EXISTS (
                    SELECT 1
                    FROM conversation_parts AS part
                    WHERE part.conversation_id = instance.conversation_id
                      AND part.part_type = 'system_event'
                      AND part.replaced_at IS NULL
                      AND part.extra_metadata->>'trigger_type' = 'artifact_action'
                      AND part.extra_metadata->>'artifact_id' = instance.id
                      AND artifact.review_resolves_on ? (part.extra_metadata->>'artifact_action')
                      AND part.started_at >= instance.updated_at AT TIME ZONE 'UTC'
                ) AS is_resolved
        ) AS review
        WHERE artifact.is_active = true
          AND artifact.requires_review = true
          AND COALESCE(instance.state->>'stream_status', 'complete')
              NOT IN ('in_progress', 'executing', 'error', 'cancelled')
          AND NOT EXISTS (
              SELECT 1
              FROM conversation_markers AS marker
              WHERE marker.conversation_id = instance.conversation_id
                AND marker.kind = 'needs_review'
                AND marker.source_type = 'artifact'
                AND marker.source_id = instance.id
          )
        """
    )


def downgrade() -> None:
    op.execute(f"DELETE FROM conversation_markers WHERE id LIKE '{_MARKER_PREFIX}%'")
