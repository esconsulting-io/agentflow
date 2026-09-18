"""Collapse Agent Lab lane metadata into candidates and responses.

Revision ID: 0238_agent_lab_candidate_response_contract
Revises: 0237_non_dispatch_retirement
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0238_agent_lab_candidate_response_contract"
down_revision = "0237_non_dispatch_retirement"
branch_labels = None
depends_on = None


def _assert_upgrade_shape() -> None:
    bind = op.get_bind()
    invalid_parent = bind.execute(
        sa.text(
            """
            WITH parent AS (
                SELECT
                    id,
                    extra_metadata->'agent_lab' AS payload,
                    CASE
                        WHEN jsonb_typeof(extra_metadata->'agent_lab'->'candidates') = 'array'
                            THEN extra_metadata->'agent_lab'->'candidates'
                        ELSE '[]'::jsonb
                    END AS candidates,
                    CASE
                        WHEN jsonb_typeof(extra_metadata->'agent_lab'->'lanes') = 'array'
                            THEN extra_metadata->'agent_lab'->'lanes'
                        ELSE '[]'::jsonb
                    END AS lanes
                FROM conversations
                WHERE origin_type = 'agent_lab'
                  AND extra_metadata->'agent_lab'->>'record_type' = 'session'
            )
            SELECT id
            FROM parent
            WHERE jsonb_typeof(payload) IS DISTINCT FROM 'object'
               OR jsonb_typeof(payload->'candidates') IS DISTINCT FROM 'array'
               OR jsonb_typeof(payload->'lanes') IS DISTINCT FROM 'array'
               OR jsonb_array_length(candidates) <> jsonb_array_length(lanes)
               OR EXISTS (
                    SELECT 1
                    FROM jsonb_array_elements(candidates) AS candidate(value)
                    WHERE jsonb_typeof(candidate.value) IS DISTINCT FROM 'object'
                       OR jsonb_typeof(candidate.value->'id') IS DISTINCT FROM 'string'
                       OR NULLIF(candidate.value->>'id', '') IS NULL
                       OR candidate.value ? 'conversation_id'
               )
               OR EXISTS (
                    SELECT 1
                    FROM jsonb_array_elements(lanes) AS lane(value)
                    WHERE jsonb_typeof(lane.value) IS DISTINCT FROM 'object'
                       OR jsonb_typeof(lane.value->'candidate_id') IS DISTINCT FROM 'string'
                       OR NULLIF(lane.value->>'candidate_id', '') IS NULL
                       OR jsonb_typeof(lane.value->'conversation_id') IS DISTINCT FROM 'string'
                       OR NULLIF(lane.value->>'conversation_id', '') IS NULL
               )
               OR EXISTS (
                    SELECT candidate.value->>'id'
                    FROM jsonb_array_elements(candidates) AS candidate(value)
                    GROUP BY candidate.value->>'id'
                    HAVING count(*) > 1
               )
               OR EXISTS (
                    SELECT lane.value->>'candidate_id'
                    FROM jsonb_array_elements(lanes) AS lane(value)
                    GROUP BY lane.value->>'candidate_id'
                    HAVING count(*) > 1
               )
               OR EXISTS (
                    SELECT lane.value->>'conversation_id'
                    FROM jsonb_array_elements(lanes) AS lane(value)
                    GROUP BY lane.value->>'conversation_id'
                    HAVING count(*) > 1
               )
               OR EXISTS (
                    SELECT 1
                    FROM jsonb_array_elements(candidates) AS candidate(value)
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM jsonb_array_elements(lanes) AS lane(value)
                        WHERE lane.value->>'candidate_id' = candidate.value->>'id'
                    )
               )
               OR EXISTS (
                    SELECT 1
                    FROM jsonb_array_elements(lanes) AS lane(value)
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM jsonb_array_elements(candidates) AS candidate(value)
                        WHERE candidate.value->>'id' = lane.value->>'candidate_id'
                    )
               )
               OR EXISTS (
                    SELECT 1
                    FROM jsonb_array_elements(lanes) AS lane(value)
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM conversations AS candidate_conversation
                        WHERE candidate_conversation.id = lane.value->>'conversation_id'
                          AND candidate_conversation.origin_type = 'agent_lab'
                          AND candidate_conversation.extra_metadata->'agent_lab'->>'record_type' = 'lane'
                          AND candidate_conversation.extra_metadata->'agent_lab'->>'session_id' = parent.id
                          AND candidate_conversation.extra_metadata->'agent_lab'->'candidate'->>'id'
                                = lane.value->>'candidate_id'
                    )
               )
            LIMIT 1
            """
        )
    ).scalar_one_or_none()
    if invalid_parent is not None:
        raise RuntimeError(
            f"Cannot collapse malformed Agent Lab experiment metadata in conversation '{invalid_parent}'"
        )

    invalid_candidate = bind.execute(
        sa.text(
            """
            SELECT conversation.id
            FROM conversations AS conversation
            WHERE conversation.origin_type = 'agent_lab'
              AND conversation.extra_metadata->'agent_lab'->>'record_type' = 'lane'
              AND (
                    jsonb_typeof(conversation.extra_metadata->'agent_lab') IS DISTINCT FROM 'object'
                    OR jsonb_typeof(conversation.extra_metadata->'agent_lab'->'session_id') IS DISTINCT FROM 'string'
                    OR NULLIF(conversation.extra_metadata->'agent_lab'->>'session_id', '') IS NULL
                    OR jsonb_typeof(conversation.extra_metadata->'agent_lab'->'candidate') IS DISTINCT FROM 'object'
                    OR jsonb_typeof(
                        conversation.extra_metadata->'agent_lab'->'candidate'->'id'
                    ) IS DISTINCT FROM 'string'
                    OR NULLIF(conversation.extra_metadata->'agent_lab'->'candidate'->>'id', '') IS NULL
                    OR NOT EXISTS (
                        SELECT 1
                        FROM conversations AS experiment
                        CROSS JOIN LATERAL jsonb_array_elements(
                            CASE
                                WHEN jsonb_typeof(
                                    experiment.extra_metadata->'agent_lab'->'candidates'
                                ) = 'array'
                                    THEN experiment.extra_metadata->'agent_lab'->'candidates'
                                ELSE '[]'::jsonb
                            END
                        ) AS candidate(value)
                        WHERE experiment.id = conversation.extra_metadata->'agent_lab'->>'session_id'
                          AND experiment.origin_type = 'agent_lab'
                          AND experiment.extra_metadata->'agent_lab'->>'record_type' = 'session'
                          AND candidate.value->>'id' = conversation.extra_metadata->'agent_lab'->'candidate'->>'id'
                    )
                  )
            LIMIT 1
            """
        )
    ).scalar_one_or_none()
    if invalid_candidate is not None:
        raise RuntimeError(f"Cannot collapse malformed Agent Lab candidate conversation '{invalid_candidate}'")

    duplicate_candidate = bind.execute(
        sa.text(
            """
            SELECT conversation.id
            FROM conversations AS conversation
            WHERE conversation.origin_type = 'agent_lab'
              AND conversation.extra_metadata->'agent_lab'->>'record_type' = 'lane'
              AND EXISTS (
                    SELECT 1
                    FROM conversations AS other
                    WHERE other.id <> conversation.id
                      AND other.origin_type = 'agent_lab'
                      AND other.extra_metadata->'agent_lab'->>'record_type' = 'lane'
                      AND other.extra_metadata->'agent_lab'->>'session_id'
                            = conversation.extra_metadata->'agent_lab'->>'session_id'
                      AND other.extra_metadata->'agent_lab'->'candidate'->>'id'
                            = conversation.extra_metadata->'agent_lab'->'candidate'->>'id'
              )
            LIMIT 1
            """
        )
    ).scalar_one_or_none()
    if duplicate_candidate is not None:
        raise RuntimeError(f"Cannot collapse duplicate Agent Lab candidate conversation '{duplicate_candidate}'")

    invalid_part = bind.execute(
        sa.text(
            """
            SELECT part.id
            FROM conversation_parts AS part
            LEFT JOIN conversations AS experiment ON experiment.id = part.conversation_id
            WHERE part.extra_metadata->>'agent_lab_event' = 'message'
              AND (
                    experiment.origin_type IS DISTINCT FROM 'agent_lab'
                    OR experiment.extra_metadata->'agent_lab'->>'record_type' IS DISTINCT FROM 'session'
                    OR jsonb_typeof(part.extra_metadata->'lanes') IS DISTINCT FROM 'array'
                    OR jsonb_array_length(
                        CASE
                            WHEN jsonb_typeof(part.extra_metadata->'lanes') = 'array'
                                THEN part.extra_metadata->'lanes'
                            ELSE '[]'::jsonb
                        END
                    ) <> jsonb_array_length(
                        CASE
                                WHEN jsonb_typeof(
                                    experiment.extra_metadata->'agent_lab'->'candidates'
                                ) = 'array'
                                THEN experiment.extra_metadata->'agent_lab'->'candidates'
                            ELSE '[]'::jsonb
                        END
                    )
                    OR EXISTS (
                        SELECT 1
                        FROM jsonb_array_elements(
                            CASE
                                WHEN jsonb_typeof(part.extra_metadata->'lanes') = 'array'
                                    THEN part.extra_metadata->'lanes'
                                ELSE '[]'::jsonb
                            END
                        ) AS lane(value)
                        WHERE jsonb_typeof(lane.value) IS DISTINCT FROM 'object'
                           OR jsonb_typeof(lane.value->'candidate_id') IS DISTINCT FROM 'string'
                           OR NULLIF(lane.value->>'candidate_id', '') IS NULL
                           OR jsonb_typeof(lane.value->'message_id') IS DISTINCT FROM 'string'
                           OR NULLIF(lane.value->>'message_id', '') IS NULL
                           OR jsonb_typeof(lane.value->'conversation_id') IS DISTINCT FROM 'string'
                           OR NULLIF(lane.value->>'conversation_id', '') IS NULL
                           OR NOT EXISTS (
                                SELECT 1
                                FROM jsonb_array_elements(
                                    CASE
                                        WHEN jsonb_typeof(
                                            experiment.extra_metadata->'agent_lab'->'candidates'
                                        ) = 'array'
                                            THEN experiment.extra_metadata->'agent_lab'->'candidates'
                                        ELSE '[]'::jsonb
                                    END
                                ) AS candidate(value)
                                WHERE candidate.value->>'id' = lane.value->>'candidate_id'
                           )
                           OR NOT EXISTS (
                                SELECT 1
                                FROM jsonb_array_elements(
                                    CASE
                                        WHEN jsonb_typeof(experiment.extra_metadata->'agent_lab'->'lanes') = 'array'
                                            THEN experiment.extra_metadata->'agent_lab'->'lanes'
                                        ELSE '[]'::jsonb
                                    END
                                ) AS candidate_lane(value)
                                WHERE candidate_lane.value->>'candidate_id' = lane.value->>'candidate_id'
                                  AND candidate_lane.value->>'conversation_id' = lane.value->>'conversation_id'
                           )
                    )
                    OR EXISTS (
                        SELECT lane.value->>'candidate_id'
                        FROM jsonb_array_elements(
                            CASE
                                WHEN jsonb_typeof(part.extra_metadata->'lanes') = 'array'
                                    THEN part.extra_metadata->'lanes'
                                ELSE '[]'::jsonb
                            END
                        ) AS lane(value)
                        GROUP BY lane.value->>'candidate_id'
                        HAVING count(*) > 1
                    )
                  )
            LIMIT 1
            """
        )
    ).scalar_one_or_none()
    if invalid_part is not None:
        raise RuntimeError(f"Cannot collapse malformed Agent Lab response metadata in part '{invalid_part}'")


def upgrade() -> None:
    _assert_upgrade_shape()

    op.execute(
        """
        UPDATE conversations AS experiment
        SET extra_metadata = jsonb_set(
            experiment.extra_metadata,
            '{agent_lab}',
            (
                ((experiment.extra_metadata->'agent_lab') - 'record_type'::text - 'lanes'::text)
                || jsonb_build_object(
                    'candidates',
                    (
                        SELECT COALESCE(
                            jsonb_agg(
                                candidate.value
                                || jsonb_build_object('conversation_id', lane.value->>'conversation_id')
                                ORDER BY candidate.ordinality
                            ),
                            '[]'::jsonb
                        )
                        FROM jsonb_array_elements(experiment.extra_metadata->'agent_lab'->'candidates')
                            WITH ORDINALITY AS candidate(value, ordinality)
                        JOIN LATERAL (
                            SELECT lane.value
                            FROM jsonb_array_elements(experiment.extra_metadata->'agent_lab'->'lanes') AS lane(value)
                            WHERE lane.value->>'candidate_id' = candidate.value->>'id'
                            LIMIT 1
                        ) AS lane ON true
                    )
                )
            ),
            false
        )
        WHERE experiment.origin_type = 'agent_lab'
          AND experiment.extra_metadata->'agent_lab'->>'record_type' = 'session'
        """
    )
    op.execute(
        """
        UPDATE conversations
        SET extra_metadata = jsonb_set(
            extra_metadata,
            '{agent_lab}',
            (
                ((extra_metadata->'agent_lab') - 'record_type'::text - 'session_id'::text - 'candidate'::text)
                || jsonb_build_object(
                    'experiment_id', extra_metadata->'agent_lab'->>'session_id',
                    'candidate_id', extra_metadata->'agent_lab'->'candidate'->>'id'
                )
            ),
            false
        )
        WHERE origin_type = 'agent_lab'
          AND extra_metadata->'agent_lab'->>'record_type' = 'lane'
        """
    )
    op.execute(
        """
        UPDATE conversation_parts
        SET extra_metadata = (
            extra_metadata - 'lanes'::text
            || jsonb_build_object(
                'responses',
                (
                    SELECT COALESCE(
                        jsonb_agg(lane.value - 'conversation_id'::text ORDER BY lane.ordinality),
                        '[]'::jsonb
                    )
                    FROM jsonb_array_elements(extra_metadata->'lanes') WITH ORDINALITY AS lane(value, ordinality)
                )
            )
        )
        WHERE extra_metadata->>'agent_lab_event' = 'message'
          AND jsonb_typeof(extra_metadata->'lanes') = 'array'
        """
    )


def downgrade() -> None:
    raise RuntimeError(
        "Revision 0238_agent_lab_candidate_response_contract is irreversible: "
        "the old duplicated Agent Lab metadata cannot be reconstructed safely"
    )
