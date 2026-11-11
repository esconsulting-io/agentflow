"""Rename Agent Lab candidate slots in persisted JSON metadata.

Revision ID: 0205_rename_agent_lab_targets_to_candidates
Revises: 0204_allow_pending_reflection_part_status
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0205_rename_agent_lab_targets_to_candidates"
down_revision = "0204_allow_pending_reflection_part_status"
branch_labels = None
depends_on = None
backward_compatible = False


def _assert_upgrade_shape() -> None:
    bind = op.get_bind()
    invalid_conversation = bind.execute(
        sa.text(
            """
            SELECT id
            FROM conversations
            WHERE extra_metadata ? 'agent_lab'
              AND (
                    (
                        (extra_metadata->'agent_lab' ? 'targets'
                         AND jsonb_typeof(extra_metadata->'agent_lab'->'targets') <> 'array')
                        OR (extra_metadata->'agent_lab' ? 'target'
                            AND jsonb_typeof(extra_metadata->'agent_lab'->'target') <> 'object')
                        OR (extra_metadata->'agent_lab' ? 'targets'
                            AND extra_metadata->'agent_lab' ? 'candidates')
                        OR (extra_metadata->'agent_lab' ? 'target'
                            AND extra_metadata->'agent_lab' ? 'candidate')
                    )
                    OR (
                        jsonb_typeof(extra_metadata->'agent_lab') <> 'object'
                        AND (extra_metadata->'agent_lab' ? 'targets'
                             OR extra_metadata->'agent_lab' ? 'target')
                    )
                  )
            LIMIT 1
            """
        )
    ).scalar_one_or_none()
    if invalid_conversation is not None:
        raise RuntimeError(
            f"Cannot rename malformed Agent Lab candidate metadata in conversation '{invalid_conversation}'"
        )

    invalid_part = bind.execute(
        sa.text(
            """
            SELECT id
            FROM conversation_parts
            WHERE (
                    (
                        extra_metadata->>'agent_lab_event' = 'message'
                        AND jsonb_typeof(extra_metadata->'lanes') IS DISTINCT FROM 'array'
                    )
                    OR (
                        jsonb_typeof(extra_metadata->'lanes') = 'array'
                        AND EXISTS (
                    SELECT 1
                    FROM jsonb_array_elements(extra_metadata->'lanes') AS lane(value)
                    WHERE jsonb_typeof(lane.value) <> 'object'
                       OR (
                            lane.value ? 'target_id'
                            AND lane.value ? 'candidate_id'
                          )
                       OR (
                            lane.value ? 'target_id'
                            AND jsonb_typeof(lane.value->'target_id') <> 'string'
                          )
                        )
                    )
                  )
            LIMIT 1
            """
        )
    ).scalar_one_or_none()
    if invalid_part is not None:
        raise RuntimeError(f"Cannot rename malformed Agent Lab candidate lane metadata in part '{invalid_part}'")


def _assert_downgrade_shape() -> None:
    bind = op.get_bind()
    invalid_conversation = bind.execute(
        sa.text(
            """
            SELECT id
            FROM conversations
            WHERE extra_metadata ? 'agent_lab'
              AND (
                    (
                        (extra_metadata->'agent_lab' ? 'candidates'
                         AND jsonb_typeof(extra_metadata->'agent_lab'->'candidates') <> 'array')
                        OR (extra_metadata->'agent_lab' ? 'candidate'
                            AND jsonb_typeof(extra_metadata->'agent_lab'->'candidate') <> 'object')
                        OR (extra_metadata->'agent_lab' ? 'candidates'
                            AND extra_metadata->'agent_lab' ? 'targets')
                        OR (extra_metadata->'agent_lab' ? 'candidate'
                            AND extra_metadata->'agent_lab' ? 'target')
                    )
                    OR (
                        jsonb_typeof(extra_metadata->'agent_lab') <> 'object'
                        AND (extra_metadata->'agent_lab' ? 'candidates'
                             OR extra_metadata->'agent_lab' ? 'candidate')
                    )
                  )
            LIMIT 1
            """
        )
    ).scalar_one_or_none()
    if invalid_conversation is not None:
        raise RuntimeError(
            f"Cannot rename malformed Agent Lab candidate metadata in conversation '{invalid_conversation}'"
        )

    invalid_part = bind.execute(
        sa.text(
            """
            SELECT id
            FROM conversation_parts
            WHERE (
                    (
                        extra_metadata->>'agent_lab_event' = 'message'
                        AND jsonb_typeof(extra_metadata->'lanes') IS DISTINCT FROM 'array'
                    )
                    OR (
                        jsonb_typeof(extra_metadata->'lanes') = 'array'
                        AND EXISTS (
                    SELECT 1
                    FROM jsonb_array_elements(extra_metadata->'lanes') AS lane(value)
                    WHERE jsonb_typeof(lane.value) <> 'object'
                       OR (
                            lane.value ? 'candidate_id'
                            AND lane.value ? 'target_id'
                          )
                       OR (
                            lane.value ? 'candidate_id'
                            AND jsonb_typeof(lane.value->'candidate_id') <> 'string'
                          )
                        )
                    )
                  )
            LIMIT 1
            """
        )
    ).scalar_one_or_none()
    if invalid_part is not None:
        raise RuntimeError(f"Cannot rename malformed Agent Lab candidate lane metadata in part '{invalid_part}'")


def upgrade() -> None:
    _assert_upgrade_shape()
    op.execute(
        """
        UPDATE conversations AS conversation
        SET extra_metadata = jsonb_set(
            conversation.extra_metadata,
            '{agent_lab}',
            (
                (conversation.extra_metadata->'agent_lab')
                - 'targets'::text
                - 'target'::text
                || CASE
                    WHEN conversation.extra_metadata->'agent_lab' ? 'targets'
                        THEN jsonb_build_object(
                            'candidates', conversation.extra_metadata->'agent_lab'->'targets'
                        )
                    WHEN conversation.extra_metadata->'agent_lab' ? 'target'
                        THEN jsonb_build_object(
                            'candidate', conversation.extra_metadata->'agent_lab'->'target'
                        )
                    ELSE '{}'::jsonb
                END
            ),
            false
        )
        WHERE conversation.extra_metadata ? 'agent_lab'
          AND (
              conversation.extra_metadata->'agent_lab' ? 'targets'
              OR conversation.extra_metadata->'agent_lab' ? 'target'
          )
        """
    )
    op.execute(
        """
        UPDATE conversations AS conversation
        SET extra_metadata = jsonb_set(
            conversation.extra_metadata,
            '{agent_lab,auto,proposals}',
            migrated.proposals,
            false
        )
        FROM (
            SELECT
                conversation.id,
                jsonb_agg(
                    CASE
                        WHEN jsonb_typeof(proposal.value) = 'object'
                         AND proposal.value ? 'approved_target_id'
                            THEN (proposal.value - 'approved_target_id'::text)
                                 || jsonb_build_object(
                                     'approved_candidate_id', proposal.value->'approved_target_id'
                                 )
                        ELSE proposal.value
                    END
                    ORDER BY proposal.ordinality
                ) AS proposals
            FROM conversations AS conversation
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE
                    WHEN jsonb_typeof(conversation.extra_metadata->'agent_lab'->'auto'->'proposals') = 'array'
                        THEN conversation.extra_metadata->'agent_lab'->'auto'->'proposals'
                    ELSE '[]'::jsonb
                END
            ) WITH ORDINALITY AS proposal(value, ordinality)
            WHERE jsonb_typeof(conversation.extra_metadata->'agent_lab'->'auto'->'proposals') = 'array'
            GROUP BY conversation.id
            HAVING bool_or(
                jsonb_typeof(proposal.value) = 'object'
                AND proposal.value ? 'approved_target_id'
            )
        ) AS migrated
        WHERE conversation.id = migrated.id
        """
    )
    op.execute(
        """
        UPDATE conversation_parts AS part
        SET extra_metadata = jsonb_set(part.extra_metadata, '{lanes}', migrated.lanes, false)
        FROM (
            SELECT
                part.id,
                jsonb_agg(
                    CASE
                        WHEN jsonb_typeof(lane.value) = 'object'
                         AND lane.value ? 'target_id'
                            THEN (lane.value - 'target_id'::text)
                                 || jsonb_build_object('candidate_id', lane.value->'target_id')
                        ELSE lane.value
                    END
                    ORDER BY lane.ordinality
                ) AS lanes
            FROM conversation_parts AS part
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE
                    WHEN jsonb_typeof(part.extra_metadata->'lanes') = 'array'
                        THEN part.extra_metadata->'lanes'
                    ELSE '[]'::jsonb
                END
            ) WITH ORDINALITY AS lane(value, ordinality)
            WHERE jsonb_typeof(part.extra_metadata->'lanes') = 'array'
            GROUP BY part.id
            HAVING bool_or(
                jsonb_typeof(lane.value) = 'object'
                AND lane.value ? 'target_id'
            )
        ) AS migrated
        WHERE part.id = migrated.id
        """
    )


def downgrade() -> None:
    _assert_downgrade_shape()
    op.execute(
        """
        UPDATE conversations AS conversation
        SET extra_metadata = jsonb_set(
            conversation.extra_metadata,
            '{agent_lab}',
            (
                (conversation.extra_metadata->'agent_lab')
                - 'candidates'::text
                - 'candidate'::text
                || CASE
                    WHEN conversation.extra_metadata->'agent_lab' ? 'candidates'
                        THEN jsonb_build_object(
                            'targets', conversation.extra_metadata->'agent_lab'->'candidates'
                        )
                    WHEN conversation.extra_metadata->'agent_lab' ? 'candidate'
                        THEN jsonb_build_object(
                            'target', conversation.extra_metadata->'agent_lab'->'candidate'
                        )
                    ELSE '{}'::jsonb
                END
            ),
            false
        )
        WHERE conversation.extra_metadata ? 'agent_lab'
          AND (
              conversation.extra_metadata->'agent_lab' ? 'candidates'
              OR conversation.extra_metadata->'agent_lab' ? 'candidate'
          )
        """
    )
    op.execute(
        """
        UPDATE conversations AS conversation
        SET extra_metadata = jsonb_set(
            conversation.extra_metadata,
            '{agent_lab,auto,proposals}',
            migrated.proposals,
            false
        )
        FROM (
            SELECT
                conversation.id,
                jsonb_agg(
                    CASE
                        WHEN jsonb_typeof(proposal.value) = 'object'
                         AND proposal.value ? 'approved_candidate_id'
                            THEN (proposal.value - 'approved_candidate_id'::text)
                                 || jsonb_build_object(
                                     'approved_target_id', proposal.value->'approved_candidate_id'
                                 )
                        ELSE proposal.value
                    END
                    ORDER BY proposal.ordinality
                ) AS proposals
            FROM conversations AS conversation
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE
                    WHEN jsonb_typeof(conversation.extra_metadata->'agent_lab'->'auto'->'proposals') = 'array'
                        THEN conversation.extra_metadata->'agent_lab'->'auto'->'proposals'
                    ELSE '[]'::jsonb
                END
            ) WITH ORDINALITY AS proposal(value, ordinality)
            WHERE jsonb_typeof(conversation.extra_metadata->'agent_lab'->'auto'->'proposals') = 'array'
            GROUP BY conversation.id
            HAVING bool_or(
                jsonb_typeof(proposal.value) = 'object'
                AND proposal.value ? 'approved_candidate_id'
            )
        ) AS migrated
        WHERE conversation.id = migrated.id
        """
    )
    op.execute(
        """
        UPDATE conversation_parts AS part
        SET extra_metadata = jsonb_set(part.extra_metadata, '{lanes}', migrated.lanes, false)
        FROM (
            SELECT
                part.id,
                jsonb_agg(
                    CASE
                        WHEN jsonb_typeof(lane.value) = 'object'
                         AND lane.value ? 'candidate_id'
                            THEN (lane.value - 'candidate_id'::text)
                                 || jsonb_build_object('target_id', lane.value->'candidate_id')
                        ELSE lane.value
                    END
                    ORDER BY lane.ordinality
                ) AS lanes
            FROM conversation_parts AS part
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE
                    WHEN jsonb_typeof(part.extra_metadata->'lanes') = 'array'
                        THEN part.extra_metadata->'lanes'
                    ELSE '[]'::jsonb
                END
            ) WITH ORDINALITY AS lane(value, ordinality)
            WHERE jsonb_typeof(part.extra_metadata->'lanes') = 'array'
            GROUP BY part.id
            HAVING bool_or(
                jsonb_typeof(lane.value) = 'object'
                AND lane.value ? 'candidate_id'
            )
        ) AS migrated
        WHERE part.id = migrated.id
        """
    )
