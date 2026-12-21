"""Retire legacy model-panel artifact types.

Revision ID: 0091_retire_legacy_model_panel_artifacts
Revises: 0090_merge_0089_heads
Create Date: 2026-06-09
"""

from __future__ import annotations

import logging

from alembic import op
import sqlalchemy as sa
from sqlalchemy.sql.elements import TextClause

revision = "0091_retire_legacy_model_panel_artifacts"
down_revision = "0090_merge_0089_heads"
branch_labels = None
depends_on = None
backward_compatible = False

_LEGACY_ARTIFACT_TYPES = (
    {
        "old_type": "model_council_debate",
        "new_type": "model_council",
        "old_tool": None,
        "new_tool": None,
    },
    {
        "old_type": "model_ballot",
        "new_type": "model_election",
        "old_tool": "model_ballot",
        "new_tool": "model_election",
    },
)


logger = logging.getLogger(__name__)


def _statement_params(statement: TextClause) -> dict[str, object]:
    return {name: bind.value for name, bind in getattr(statement, "_bindparams", {}).items()}


def _execute_sql(statement: TextClause, *, action: str) -> None:
    sql_preview = " ".join(str(statement).split())
    params = _statement_params(statement)
    logger.info(f"Executing {revision}.{action}: sql={sql_preview} params={params}")
    result = op.get_bind().execute(statement)
    logger.info(f"Completed {revision}.{action}: rowcount={getattr(result, 'rowcount', None)}")


def upgrade() -> None:
    # Alembic runs PostgreSQL revisions inside one transaction. These per-type
    # statements do not commit independently; if a later mapping fails, the
    # whole revision rolls back together.
    for mapping in _LEGACY_ARTIFACT_TYPES:
        _migrate_artifact_type(
            old_type=mapping["old_type"],
            new_type=mapping["new_type"],
            old_tool=mapping["old_tool"],
            new_tool=mapping["new_tool"],
        )


def downgrade() -> None:
    # Keep rollback atomic for the same reason as upgrade().
    for mapping in reversed(_LEGACY_ARTIFACT_TYPES):
        # Catalog rows are not renamed during upgrade; the legacy row stays under
        # mapping["old_type"] and is only deactivated, so rollback restores that
        # original catalog name.
        _migrate_artifact_type(
            old_type=mapping["new_type"],
            new_type=mapping["old_type"],
            old_tool=mapping["new_tool"],
            new_tool=mapping["old_tool"],
            restore_catalog_name=mapping["old_type"],
        )


def _migrate_artifact_type(
    *,
    old_type: str,
    new_type: str,
    old_tool: str | None,
    new_tool: str | None,
    restore_catalog_name: str | None = None,
) -> None:
    # These legacy model-panel artifacts share the same payload shape as their
    # canonical replacements. Only type/tool discriminators changed.
    # Rewrite only the agent-text part that created each artifact. The regex is
    # scoped to primary-key-selected source parts, not a conversation history
    # scan, and the global replacement updates all same-type markers in one pass.
    _execute_sql(
        sa.text(
            """
            WITH source_parts AS (
                SELECT DISTINCT artifact.created_by_part_id AS part_id
                FROM artifact_instances AS artifact
                WHERE artifact.artifact_type = :old_type
                    AND artifact.created_by_part_id IS NOT NULL
            )
            UPDATE conversation_parts AS part
            SET content = regexp_replace(
                part.content,
                '\\[artifact:' || :old_type || ':' || '(art_[[:alnum:]_]+)\\]',
                '[artifact:' || :new_type || ':\\1]',
                'g'
            )
            FROM source_parts AS source
            WHERE part.id = source.part_id
                AND part.part_type = 'agent_text'
                AND part.content IS NOT NULL;
            """
        ).bindparams(old_type=old_type, new_type=new_type),
        action=f"rewrite_{old_type}_artifact_markers",
    )
    if old_tool and new_tool:
        _execute_sql(
            sa.text(
                """
                UPDATE conversation_parts
                SET tool_name = :new_tool
                WHERE tool_name = :old_tool;
                """
            ).bindparams(old_tool=old_tool, new_tool=new_tool),
            action=f"rewrite_{old_tool}_tool_name",
        )
    _execute_sql(
        sa.text(
            """
            UPDATE conversation_parts
            SET output_data = jsonb_set(
                CASE
                    WHEN output_data ? 'type' THEN jsonb_set(
                        output_data,
                        '{type}',
                        to_jsonb(replace(output_data->>'type', :old_event_prefix, :new_event_prefix)),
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
        ).bindparams(
            old_type=old_type,
            new_type=new_type,
            old_event_prefix=old_tool or old_type,
            new_event_prefix=new_tool or new_type,
        ),
        action=f"rewrite_{old_type}_output_data",
    )
    _execute_sql(
        sa.text(
            """
            UPDATE artifact_instances
            SET artifact_type = :new_type,
                updated_at = CURRENT_TIMESTAMP
            WHERE artifact_type = :old_type;
            """
        ).bindparams(old_type=old_type, new_type=new_type),
        action=f"rewrite_{old_type}_artifact_instances",
    )

    catalog_name = restore_catalog_name or old_type
    _execute_sql(
        sa.text(
            """
            UPDATE artifacts
            SET is_active = :is_active,
                updated_at = CURRENT_TIMESTAMP
            WHERE name = :catalog_name
                AND created_by_user_id IS NULL;
            """
        ).bindparams(catalog_name=catalog_name, is_active=restore_catalog_name is not None),
        action=f"set_{catalog_name}_catalog_active",
    )
