"""Canonicalize knowledge-base resource bindings to UUID identity.

Revision ID: 0249_canonicalize_kb_resource_bindings
Revises: 0248_kb_upload_custody_lease
Create Date: 2026-09-16
"""

from __future__ import annotations

from alembic import op

revision = "0249_canonicalize_kb_resource_bindings"
down_revision = "0248_kb_upload_custody_lease"
branch_labels = None
depends_on = None
backward_compatible = False

_KB_BINDING = "replace(lower(binding.resource_type), '-', '_') = 'knowledge_base'"
_RESOLVED_KB_ID = """
coalesce(
    (
        SELECT exact_kb.id
        FROM knowledge_bases AS exact_kb
        WHERE exact_kb.id::text = binding.resource_id
    ),
    (
        SELECT legacy_kb.id
        FROM knowledge_bases AS legacy_kb
        WHERE legacy_kb.name = binding.resource_id
          AND legacy_kb.owner_provider = binding.provider
          AND legacy_kb.owner_scope_type = binding.scope_type
          AND legacy_kb.owner_scope_id = binding.scope_id
    )
)
"""


def upgrade() -> None:
    # Exact UUID identity always wins. A historical name alias is safe only
    # when it resolves inside the binding's own owner scope. The migration has
    # no external scope directory with which to prove ancestry. Unresolved
    # grants fail closed by removal; unresolved denials abort so the migration
    # can never restore access by silently deleting a historical remove rule.
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM scoped_resource_bindings AS binding
                WHERE {_KB_BINDING}
                  AND NOT EXISTS (
                      SELECT 1 FROM knowledge_bases AS exact_kb
                      WHERE exact_kb.id::text = binding.resource_id
                  )
                  AND 1 < (
                      SELECT count(*) FROM knowledge_bases AS legacy_kb
                      WHERE legacy_kb.name = binding.resource_id
                        AND legacy_kb.owner_provider = binding.provider
                        AND legacy_kb.owner_scope_type = binding.scope_type
                        AND legacy_kb.owner_scope_id = binding.scope_id
                  )
            ) THEN
                RAISE EXCEPTION
                    'knowledge-base resource binding has an ambiguous name in its owner scope';
            END IF;
        END
        $$;
        """
    )

    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM scoped_resource_bindings AS binding
                WHERE {_KB_BINDING}
                  AND {_RESOLVED_KB_ID} IS NULL
                  AND binding.binding_action <> 'add'
            ) THEN
                RAISE EXCEPTION
                    'unresolved knowledge-base deny binding requires manual UUID canonicalization';
            END IF;
        END
        $$;
        """
    )

    # Revoke every scope whose effective binding identity will change. This
    # covers historical orphans, type aliases and name-to-UUID rewrites; a
    # pre-migration runtime snapshot must never outlive the canonical policy.
    op.execute(
        f"""
        WITH affected_scopes AS (
            SELECT DISTINCT binding.provider, binding.scope_type, binding.scope_id
            FROM scoped_resource_bindings AS binding
            WHERE {_KB_BINDING}
              AND (
                  {_RESOLVED_KB_ID} IS NULL
                  OR binding.resource_type <> 'knowledge_base'
                  OR binding.resource_id <> ({_RESOLVED_KB_ID})::text
              )
        )
        UPDATE runtime_session_snapshots AS snapshot
        SET revoked_at = now()
        WHERE snapshot.revoked_at IS NULL
          AND EXISTS (
              SELECT 1
              FROM runtime_session_scope_members AS member
              JOIN affected_scopes AS affected
                ON affected.provider = member.provider
               AND affected.scope_type = member.scope_type
               AND affected.scope_id = member.scope_id
              WHERE member.snapshot_id = snapshot.id
          )
        """
    )
    op.execute(
        f"""
        DELETE FROM scoped_resource_bindings AS binding
        WHERE {_KB_BINDING}
          AND {_RESOLVED_KB_ID} IS NULL
          AND binding.binding_action = 'add'
        """
    )

    # Canonicalization changes both the type and identifier. Collapse rows
    # only when their complete policy payloads are identical; conflicting
    # policy is never guessed or merged.
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM scoped_resource_bindings AS binding
                WHERE {_KB_BINDING}
                GROUP BY binding.provider,
                         binding.scope_type,
                         binding.scope_id,
                         ({_RESOLVED_KB_ID})
                HAVING count(*) > 1
                   AND count(DISTINCT (
                       binding.binding_action,
                       binding.binding_document,
                       binding.inheritance_policy,
                       binding.included_external_scope_ids,
                       binding.excluded_external_scope_ids
                   )) > 1
            ) THEN
                RAISE EXCEPTION
                    'knowledge-base resource bindings conflict after UUID canonicalization';
            END IF;
        END
        $$;
        """
    )
    op.execute(
        f"""
        WITH ranked AS (
            SELECT binding.id,
                   row_number() OVER (
                       PARTITION BY binding.provider,
                                    binding.scope_type,
                                    binding.scope_id,
                                    ({_RESOLVED_KB_ID})
                       ORDER BY binding.created_at, binding.id
                   ) AS canonical_rank
            FROM scoped_resource_bindings AS binding
            WHERE {_KB_BINDING}
        )
        DELETE FROM scoped_resource_bindings AS binding
        USING ranked
        WHERE binding.id = ranked.id
          AND ranked.canonical_rank > 1
        """
    )
    op.execute(
        f"""
        UPDATE scoped_resource_bindings AS binding
        SET resource_type = 'knowledge_base',
            resource_id = ({_RESOLVED_KB_ID})::text,
            updated_at = now()
        WHERE {_KB_BINDING}
        """
    )


def downgrade() -> None:
    # Canonical UUID identities are valid in both directions and cannot be
    # losslessly converted back to whichever alias an older client supplied.
    pass
