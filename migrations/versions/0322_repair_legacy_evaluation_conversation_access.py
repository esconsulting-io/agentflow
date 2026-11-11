"""Repair legacy evaluation conversation ownership and reviewer access.

Revision ID: 0322_repair_legacy_evaluation_conversation_access
Revises: 0321_maintenance_runtime_scope_snapshot
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0322_repair_legacy_evaluation_conversation_access"
down_revision = "0321_maintenance_runtime_scope_snapshot"
branch_labels = None
depends_on = None
backward_compatible = False

_EXPERIMENT_ORIGIN_TYPE = "experiment"
# Existing owner shares move into the API-managed share lifecycle.
_LEGACY_OWNER_GRANT_SOURCE = "conversation_access_share"
# Freeze the canonical service principal here; migrations must not change if
# the application's identity construction evolves later.
_EVALUATION_SERVICE_OWNER_ID = "afp:v1:service:YWdlbnRmbG93:YWdlbnRmbG93Oi8vZXZhbHVhdGlvbnM:ZXZhbHVhdGlvbi1ydW5uZXI"


def upgrade() -> None:
    bind = op.get_bind()
    bind.execute(sa.text("SET LOCAL lock_timeout = '5s'"))
    bind.execute(sa.text("SET LOCAL statement_timeout = '30s'"))
    service_owner_id = _EVALUATION_SERVICE_OWNER_ID
    conflicting_origin_groups = bind.execute(
        sa.text(
            """
            SELECT COUNT(*)
            FROM (
                SELECT origin_id, COALESCE(scope_partition_key, '') AS scope_partition_key
                FROM conversations
                WHERE origin_type = :origin_type AND origin_id IS NOT NULL
                GROUP BY origin_id, COALESCE(scope_partition_key, '')
                HAVING COUNT(*) > 1
                   AND BOOL_OR(owner_user_id IS DISTINCT FROM CAST(:service_owner_id AS VARCHAR(255)))
            ) AS conflicting_origins
            """
        ),
        {"origin_type": _EXPERIMENT_ORIGIN_TYPE, "service_owner_id": service_owner_id},
    ).scalar_one()
    if conflicting_origin_groups:
        raise RuntimeError(
            "Cannot repair legacy evaluation conversation ownership while "
            f"{conflicting_origin_groups} experiment origin group(s) would collide with the service owner's "
            "conversation uniqueness constraint. Resolve those duplicates before migrating."
        )

    bind.execute(
        sa.text(
            """
            UPDATE conversation_grants AS legacy_grant
            SET access_level = 'viewer',
                grant_source = :legacy_owner_source,
                granted_by_user_id = CAST(:service_owner_id AS VARCHAR(255)),
                updated_at = now()
            FROM conversations AS conversation
            WHERE legacy_grant.conversation_id = conversation.id
              AND conversation.origin_type = :origin_type
              AND legacy_grant.grantee_type = 'user'
              AND legacy_grant.grantee_id IS DISTINCT FROM CAST(:service_owner_id AS VARCHAR(255))
              AND legacy_grant.access_level = 'owner'
              AND legacy_grant.revoked_at IS NULL
            """
        ),
        {
            "origin_type": _EXPERIMENT_ORIGIN_TYPE,
            "service_owner_id": service_owner_id,
            "legacy_owner_source": _LEGACY_OWNER_GRANT_SOURCE,
        },
    )
    bind.execute(
        sa.text(
            """
            INSERT INTO conversation_grants (
                id, conversation_id, grantee_type, grantee_id, access_level,
                grant_source, granted_by_user_id, created_at, updated_at
            )
            SELECT
                'cg_owner_' || gen_random_uuid()::text,
                conversation.id,
                'user',
                CAST(:service_owner_id AS VARCHAR(255)),
                'owner',
                'owner',
                CAST(:service_owner_id AS VARCHAR(255)),
                now(),
                now()
            FROM conversations AS conversation
            WHERE conversation.origin_type = :origin_type
              AND conversation.owner_user_id IS DISTINCT FROM CAST(:service_owner_id AS VARCHAR(255))
            ON CONFLICT (conversation_id, grantee_type, grantee_id) WHERE revoked_at IS NULL
            DO UPDATE SET
                access_level = 'owner',
                grant_source = 'owner',
                granted_by_user_id = EXCLUDED.granted_by_user_id,
                updated_at = now()
            """
        ),
        {"origin_type": _EXPERIMENT_ORIGIN_TYPE, "service_owner_id": service_owner_id},
    )
    bind.execute(
        sa.text(
            """
            UPDATE conversations
            SET owner_user_id = CAST(:service_owner_id AS VARCHAR(255))
            WHERE origin_type = :origin_type
              AND owner_user_id IS DISTINCT FROM CAST(:service_owner_id AS VARCHAR(255))
            """
        ),
        {"origin_type": _EXPERIMENT_ORIGIN_TYPE, "service_owner_id": service_owner_id},
    )
    # Preserve the historical run-owner viewer grant for candidate conversations.
    # This is separate from the old conversation owner grant above: the run owner
    # is the human who reviews the candidate and may not match the legacy owner.
    bind.execute(
        sa.text(
            """
            INSERT INTO conversation_grants (
                id, conversation_id, grantee_type, grantee_id, access_level,
                grant_source, granted_by_user_id, created_at, updated_at
            )
            SELECT
                'cg_eval_' || md5(source.conversation_id || ':' || source.owner_user_id),
                source.conversation_id,
                'user',
                source.owner_user_id,
                'viewer',
                'conversation_access_share',
                source.owner_user_id,
                source.created_at,
                source.updated_at
            FROM (
                SELECT DISTINCT
                    conversation.id AS conversation_id,
                    run.owner_user_id,
                    conversation.created_at,
                    conversation.updated_at
                FROM conversations AS conversation
                JOIN evaluation_candidate_attempts AS candidate
                  ON candidate.conversation_id = conversation.id
                JOIN evaluation_questions AS question
                  ON question.id = candidate.question_id
                JOIN evaluation_runs AS run
                  ON run.id = question.run_id
                WHERE conversation.origin_type = :origin_type
                  AND run.owner_user_id IS NOT NULL
            ) AS source
            ON CONFLICT DO NOTHING
            """
        ),
        {"origin_type": _EXPERIMENT_ORIGIN_TYPE},
    )


def downgrade() -> None:
    service_owned_experiments = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT COUNT(*) FROM conversations "
                "WHERE origin_type = :origin_type "
                "AND owner_user_id = CAST(:service_owner_id AS VARCHAR(255))"
            ),
            {"origin_type": _EXPERIMENT_ORIGIN_TYPE, "service_owner_id": _EVALUATION_SERVICE_OWNER_ID},
        )
        .scalar_one()
    )
    if service_owned_experiments:
        raise RuntimeError(
            "Cannot safely restore legacy evaluation conversation access: the original owner may have been NULL "
            "and later evaluation conversations may already use the service identity."
        )
