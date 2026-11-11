"""Rename the legacy council artifact catalog/runtime rows.

Revision ID: 0079_retire_jedi_council_artifact
Revises: 0078_backfill_invalid_gpt55_mini_models
Create Date: 2026-05-31
"""

from alembic import op
import sqlalchemy as sa

revision = "0079_retire_jedi_council_artifact"
down_revision = "0078_backfill_invalid_gpt55_mini_models"
branch_labels = None
depends_on = None
backward_compatible = False

_OLD_TYPE = "jedi_council_debate"
_NEW_TYPE = "model_council"
_OLD_TOOL = "jedi_council"
_NEW_TOOL = "model_council"


def upgrade() -> None:
    # Runtime instances have the same payload shape after the rename except
    # turns now use ``speaker`` instead of ``jedi`` and newer renderers can use
    # a stored ``rounds`` count. Migrate historical instances so conversation
    # replay still has an active renderer.
    op.execute(
        sa.text(
            """
            WITH migrated AS (
                SELECT
                    id,
                    CASE
                        WHEN jsonb_typeof(content->'turns') = 'array' THEN
                            jsonb_set(
                                content,
                                '{turns}',
                                COALESCE(
                                    (
                                        SELECT jsonb_agg(
                                            CASE
                                                WHEN jsonb_typeof(turn_value) = 'object'
                                                    AND turn_value ? 'jedi'
                                                    AND NOT turn_value ? 'speaker'
                                                THEN (turn_value - 'jedi')
                                                    || jsonb_build_object('speaker', turn_value->'jedi')
                                                ELSE turn_value
                                            END
                                            ORDER BY turn_ordinality
                                        )
                                        FROM jsonb_array_elements(content->'turns')
                                            WITH ORDINALITY AS turns(turn_value, turn_ordinality)
                                    ),
                                    '[]'::jsonb
                                ),
                                false
                            )
                        ELSE content
                    END AS content_with_speakers
                FROM artifact_instances
                WHERE artifact_type = :old_type
            ),
            rounded AS (
                SELECT
                    id,
                    CASE
                        WHEN content_with_speakers ? 'rounds' OR round_count IS NULL THEN content_with_speakers
                        ELSE jsonb_set(content_with_speakers, '{rounds}', to_jsonb(round_count), true)
                    END AS migrated_content
                FROM (
                    SELECT
                        migrated.*,
                        (
                            SELECT MAX((turn_value->>'round')::int)
                            FROM jsonb_array_elements(
                                CASE
                                    WHEN jsonb_typeof(content_with_speakers->'turns') = 'array'
                                    THEN content_with_speakers->'turns'
                                    ELSE '[]'::jsonb
                                END
                            ) AS turns(turn_value)
                            WHERE jsonb_typeof(turn_value) = 'object'
                                AND turn_value->>'round' ~ '^[0-9]+$'
                        ) AS round_count
                    FROM migrated
                ) AS with_round_count
            )
            UPDATE artifact_instances AS artifact
            SET artifact_type = :new_type,
                content = rounded.migrated_content,
                updated_at = CURRENT_TIMESTAMP
            FROM rounded
            WHERE artifact.id = rounded.id;
            """
        ).bindparams(old_type=_OLD_TYPE, new_type=_NEW_TYPE)
    )

    op.execute(
        sa.text(
            """
            UPDATE conversation_parts
            SET tool_name = :new_tool
            WHERE tool_name = :old_tool;
            """
        ).bindparams(old_tool=_OLD_TOOL, new_tool=_NEW_TOOL)
    )
    op.execute(
        sa.text(
            """
            UPDATE conversation_parts
            SET output_data = jsonb_set(
                CASE
                    WHEN output_data ? 'type' THEN jsonb_set(
                        output_data,
                        '{type}',
                        to_jsonb(replace(output_data->>'type', :old_tool, :new_tool)),
                        false
                    )
                    ELSE output_data
                END,
                '{artifact_type}',
                to_jsonb(CAST(:new_type AS text)),
                false
            )
            WHERE output_data->>'artifact_type' = :old_type;
            """
        ).bindparams(old_type=_OLD_TYPE, new_type=_NEW_TYPE, old_tool=_OLD_TOOL, new_tool=_NEW_TOOL)
    )
    op.execute(
        sa.text(
            """
            WITH migrated AS (
                SELECT
                    id,
                    CASE
                        WHEN jsonb_typeof(output_data->'content'->'turns') = 'array' THEN
                            jsonb_set(
                                output_data->'content',
                                '{turns}',
                                COALESCE(
                                    (
                                        SELECT jsonb_agg(
                                            CASE
                                                WHEN jsonb_typeof(turn_value) = 'object'
                                                    AND turn_value ? 'jedi'
                                                    AND NOT turn_value ? 'speaker'
                                                THEN (turn_value - 'jedi')
                                                    || jsonb_build_object('speaker', turn_value->'jedi')
                                                ELSE turn_value
                                            END
                                            ORDER BY turn_ordinality
                                        )
                                        FROM jsonb_array_elements(output_data->'content'->'turns')
                                            WITH ORDINALITY AS turns(turn_value, turn_ordinality)
                                    ),
                                    '[]'::jsonb
                                ),
                                false
                            )
                        ELSE output_data->'content'
                    END AS content_with_speakers
                FROM conversation_parts
                WHERE output_data->>'artifact_type' = :new_type
                    AND jsonb_typeof(output_data->'content') = 'object'
            ),
            rounded AS (
                SELECT
                    id,
                    CASE
                        WHEN content_with_speakers ? 'rounds' OR round_count IS NULL THEN content_with_speakers
                        ELSE jsonb_set(content_with_speakers, '{rounds}', to_jsonb(round_count), true)
                    END AS migrated_content
                FROM (
                    SELECT
                        migrated.*,
                        (
                            SELECT MAX((turn_value->>'round')::int)
                            FROM jsonb_array_elements(
                                CASE
                                    WHEN jsonb_typeof(content_with_speakers->'turns') = 'array'
                                    THEN content_with_speakers->'turns'
                                    ELSE '[]'::jsonb
                                END
                            ) AS turns(turn_value)
                            WHERE jsonb_typeof(turn_value) = 'object'
                                AND turn_value->>'round' ~ '^[0-9]+$'
                        ) AS round_count
                    FROM migrated
                ) AS with_round_count
            )
            UPDATE conversation_parts AS part
            SET output_data = jsonb_set(part.output_data, '{content}', rounded.migrated_content, false)
            FROM rounded
            WHERE part.id = rounded.id;
            """
        ).bindparams(new_type=_NEW_TYPE)
    )
    op.execute(
        sa.text(
            """
            UPDATE conversation_parts
            SET content = replace(content, '[artifact:' || :old_type || ':', '[artifact:' || :new_type || ':')
            WHERE content LIKE ('%[artifact:' || :old_type || ':%');
            """
        ).bindparams(old_type=_OLD_TYPE, new_type=_NEW_TYPE)
    )

    # Keep the old catalog row around for referential integrity, but hide it
    # from artifact type lists and future model context.
    op.execute(
        sa.text(
            """
            UPDATE artifacts
            SET is_active = false,
                updated_at = CURRENT_TIMESTAMP
            WHERE name = :old_type;
            """
        ).bindparams(old_type=_OLD_TYPE)
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            WITH migrated AS (
                SELECT
                    id,
                    CASE
                        WHEN jsonb_typeof(content->'turns') = 'array' THEN
                            jsonb_set(
                                content - 'rounds',
                                '{turns}',
                                COALESCE(
                                    (
                                        SELECT jsonb_agg(
                                            CASE
                                                WHEN jsonb_typeof(turn_value) = 'object'
                                                    AND turn_value ? 'speaker'
                                                    AND NOT turn_value ? 'jedi'
                                                THEN (turn_value - 'speaker')
                                                    || jsonb_build_object('jedi', turn_value->'speaker')
                                                ELSE turn_value
                                            END
                                            ORDER BY turn_ordinality
                                        )
                                        FROM jsonb_array_elements(content->'turns')
                                            WITH ORDINALITY AS turns(turn_value, turn_ordinality)
                                    ),
                                    '[]'::jsonb
                                ),
                                false
                            )
                        ELSE content - 'rounds'
                    END AS migrated_content
                FROM artifact_instances
                WHERE artifact_type = :new_type
            )
            UPDATE artifact_instances AS artifact
            SET artifact_type = :old_type,
                content = migrated.migrated_content,
                updated_at = CURRENT_TIMESTAMP
            FROM migrated
            WHERE artifact.id = migrated.id;
            """
        ).bindparams(old_type=_OLD_TYPE, new_type=_NEW_TYPE)
    )
    op.execute(
        sa.text(
            """
            UPDATE conversation_parts
            SET tool_name = :old_tool
            WHERE tool_name = :new_tool;
            """
        ).bindparams(old_tool=_OLD_TOOL, new_tool=_NEW_TOOL)
    )
    op.execute(
        sa.text(
            """
            UPDATE conversation_parts
            SET output_data = jsonb_set(
                CASE
                    WHEN output_data ? 'type' THEN jsonb_set(
                        output_data,
                        '{type}',
                        to_jsonb(replace(output_data->>'type', :new_tool, :old_tool)),
                        false
                    )
                    ELSE output_data
                END,
                '{artifact_type}',
                to_jsonb(CAST(:old_type AS text)),
                false
            )
            WHERE output_data->>'artifact_type' = :new_type;
            """
        ).bindparams(old_type=_OLD_TYPE, new_type=_NEW_TYPE, old_tool=_OLD_TOOL, new_tool=_NEW_TOOL)
    )
    op.execute(
        sa.text(
            """
            WITH migrated AS (
                SELECT
                    id,
                    CASE
                        WHEN jsonb_typeof(output_data->'content'->'turns') = 'array' THEN
                            jsonb_set(
                                output_data->'content' - 'rounds',
                                '{turns}',
                                COALESCE(
                                    (
                                        SELECT jsonb_agg(
                                            CASE
                                                WHEN jsonb_typeof(turn_value) = 'object'
                                                    AND turn_value ? 'speaker'
                                                    AND NOT turn_value ? 'jedi'
                                                THEN (turn_value - 'speaker')
                                                    || jsonb_build_object('jedi', turn_value->'speaker')
                                                ELSE turn_value
                                            END
                                            ORDER BY turn_ordinality
                                        )
                                        FROM jsonb_array_elements(output_data->'content'->'turns')
                                            WITH ORDINALITY AS turns(turn_value, turn_ordinality)
                                    ),
                                    '[]'::jsonb
                                ),
                                false
                            )
                        ELSE output_data->'content' - 'rounds'
                    END AS migrated_content
                FROM conversation_parts
                WHERE output_data->>'artifact_type' = :old_type
                    AND jsonb_typeof(output_data->'content') = 'object'
            )
            UPDATE conversation_parts AS part
            SET output_data = jsonb_set(part.output_data, '{content}', migrated.migrated_content, false)
            FROM migrated
            WHERE part.id = migrated.id;
            """
        ).bindparams(old_type=_OLD_TYPE)
    )
    op.execute(
        sa.text(
            """
            UPDATE conversation_parts
            SET content = replace(content, '[artifact:' || :new_type || ':', '[artifact:' || :old_type || ':')
            WHERE content LIKE ('%[artifact:' || :new_type || ':%');
            """
        ).bindparams(old_type=_OLD_TYPE, new_type=_NEW_TYPE)
    )
    op.execute(
        sa.text(
            """
            UPDATE artifacts
            SET is_active = true,
                updated_at = CURRENT_TIMESTAMP
            WHERE name = :old_type;
            """
        ).bindparams(old_type=_OLD_TYPE)
    )
