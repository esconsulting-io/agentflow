"""Migrate deployed custom artifacts to the semantic render contract.

Revision ID: 0142_migrate_custom_artifact_contract
Revises: 0141_merge_custom_artifact_guardrails_heads
Create Date: 2026-07-17
"""

from alembic import op

revision = "0142_migrate_custom_artifact_contract"
down_revision = "0141_merge_custom_artifact_guardrails_heads"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # Flat text/list specs retain their JSON content types, so they can be
    # converted without inventing semantics. The former metric and status
    # fields cannot: their content and configuration lack the required number
    # and option contracts, respectively.
    op.execute(
        """
        UPDATE artifacts AS artifact
        SET render_spec = converted.render_spec,
            updated_at = CURRENT_TIMESTAMP
        FROM (
            SELECT artifact.id,
                jsonb_build_object(
                    'version', 1,
                    'sections', jsonb_build_array(
                        jsonb_build_object(
                            'key', 'overview',
                            'title', 'Overview',
                            'fields', jsonb_agg(
                                jsonb_build_object(
                                    'key', field.value->>'key',
                                    'label', field.value->>'label',
                                    'kind', field.value->>'kind'
                                ) ORDER BY field.ordinality
                            )
                        )
                    )
                ) AS render_spec
            FROM artifacts AS artifact
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE
                    WHEN jsonb_typeof(artifact.render_spec->'fields') = 'array'
                        THEN artifact.render_spec->'fields'
                    ELSE '[]'::jsonb
                END
            ) WITH ORDINALITY AS field(value, ordinality)
            WHERE jsonb_typeof(artifact.render_spec) = 'object'
                AND artifact.render_spec ? 'fields'
            GROUP BY artifact.id
            HAVING count(*) BETWEEN 1 AND 12
                AND bool_and(field.value->>'kind' IN ('text', 'list'))
        ) AS converted
        WHERE artifact.id = converted.id
        """
    )
    op.execute(
        """
        UPDATE artifacts
        SET available = false,
            render_spec = NULL,
            example_content = NULL,
            updated_at = CURRENT_TIMESTAMP
        WHERE jsonb_typeof(render_spec) = 'object'
            AND render_spec ? 'fields'
        """
    )

    op.execute(
        """
        UPDATE artifact_instances AS artifact
        SET content = converted.content,
            state = artifact.state - 'discarded' - 'discarded_at',
            updated_at = CURRENT_TIMESTAMP
        FROM (
            SELECT artifact.id,
                jsonb_build_object(
                    'render_spec', jsonb_build_object(
                        'version', 1,
                        'sections', jsonb_build_array(
                            jsonb_build_object(
                                'key', 'overview',
                                'title', 'Overview',
                                'fields', jsonb_agg(
                                    jsonb_build_object(
                                        'key', field.value->>'key',
                                        'label', field.value->>'label',
                                        'kind', field.value->>'kind'
                                    ) ORDER BY field.ordinality
                                )
                            )
                        )
                    ),
                    'example_content', artifact.content->'example_content'
                ) AS content
            FROM artifact_instances AS artifact
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE
                    WHEN jsonb_typeof(artifact.content->'render_spec'->'fields') = 'array'
                        THEN artifact.content->'render_spec'->'fields'
                    ELSE '[]'::jsonb
                END
            ) WITH ORDINALITY AS field(value, ordinality)
            WHERE artifact.artifact_type = 'draft_artifact_renderer'
                AND NOT artifact.state @> '{"discarded": true}'::jsonb
                AND jsonb_typeof(artifact.content->'render_spec') = 'object'
                AND artifact.content->'render_spec' ? 'fields'
            GROUP BY artifact.id, artifact.content
            HAVING count(*) BETWEEN 1 AND 12
                AND bool_and(field.value->>'kind' IN ('text', 'list'))
        ) AS converted
        WHERE artifact.id = converted.id
        """
    )
    op.execute(
        """
        WITH retired AS (
            UPDATE artifact_instances
            SET content = '{}'::jsonb,
                state = '{}'::jsonb,
                updated_at = CURRENT_TIMESTAMP
            WHERE artifact_type = 'draft_artifact_renderer'
                AND (
                    state @> '{"discarded": true}'::jsonb
                    OR content ? 'component_source'
                    OR (
                        jsonb_typeof(content->'render_spec') = 'object'
                        AND content->'render_spec' ? 'fields'
                    )
                )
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
    raise RuntimeError("0142_migrate_custom_artifact_contract cannot be reversed safely")
