"""Move assignments off the retired file and KB-catalog tools.

``read_file`` is replaced by ``read_attachment``, ``list_directory`` by ``search_attachments``, and
``list_knowledge_bases`` by the ``available_knowledge_bases`` prompt block. This runs before the service boots and
syncs code tools, so the boot-time prune of removed tools never sees an assignment that has not been carried over.

* Successor ``tools`` rows are seeded by name when absent; the boot sync fills in their definitions.
* Every ``agent_tools`` row of a retired file tool is copied to its successor with ``assignment_source``,
  ``is_active`` and ``config`` unchanged. An existing successor row is an explicit decision and wins.
* Every user-configured prompt composition of an agent with an active ``list_knowledge_bases`` assignment gains
  ``available_knowledge_bases`` at the end of its conversation-context lane. System-default compositions are
  re-seeded by tenant bootstrap, which also materializes the agent-owned snapshot row for the block.
* ``list_knowledge_bases`` rows created by KB-capability convergence are deleted: neither the removed-tool prune
  nor KB convergence touches them once the tool leaves the KB bundle.
* ``write_file`` and ``edit_file`` drop the catalog approval default they carried; approval settings on individual
  assignments are untouched.

No ``tools`` row is deleted: ``agent_tools`` cascades from it, and the deactivated row keeps stored timelines'
labels and icons resolving.

Revision ID: 0278_retire_workspace_file_tools
Revises: 0277_reuse_inactive_catalog_names
Create Date: 2026-10-01
"""

from __future__ import annotations

import json

from alembic import op
import sqlalchemy as sa

revision = "0278_retire_workspace_file_tools"
down_revision = "0277_reuse_inactive_catalog_names"
branch_labels = None
depends_on = None
backward_compatible = False

_SUCCESSORS = (("read_file", "read_attachment"), ("list_directory", "search_attachments"))
_KB_CATALOG_BLOCK = "available_knowledge_bases"
# Prompt Builder lanes in render order (framework/prompts/catalog.py); the KB catalog is a dynamic system block.
_LANE_RANKS = {"agent_instructions": 0, "conversation_context": 1, "user_turn_context": 2, "reminders": 3}
_KB_CATALOG_LANE_RANK = _LANE_RANKS["conversation_context"]


def _lane_rank(*, block_type: str, message: str, tags: list[str]) -> int:
    if message == "system" and block_type == "static":
        return _LANE_RANKS["agent_instructions"]
    if message == "system":
        return _LANE_RANKS["conversation_context"]
    if "reminder" in tags:
        return _LANE_RANKS["reminders"]
    return _LANE_RANKS["user_turn_context"]


def _with_kb_catalog(block_ids: list[str], lane_ranks: dict[str, int]) -> list[str]:
    """Insert the KB catalog beside its sibling catalogs, else after the last block of its lane."""
    if "available_artifacts" in block_ids:
        insert_at = block_ids.index("available_artifacts") + 1
        return [*block_ids[:insert_at], _KB_CATALOG_BLOCK, *block_ids[insert_at:]]
    for sibling in ("available_skills", "available_wiki"):
        if sibling in block_ids:
            insert_at = block_ids.index(sibling)
            return [*block_ids[:insert_at], _KB_CATALOG_BLOCK, *block_ids[insert_at:]]
    insert_at = len(block_ids)
    for index, block_id in enumerate(block_ids):
        # A block with no active row cannot be ranked. It is skipped rather than failing the
        # tenant's whole migration over where one prompt block is placed.
        if block_id not in lane_ranks:
            continue
        if lane_ranks[block_id] > _KB_CATALOG_LANE_RANK:
            insert_at = index
            break
    return [*block_ids[:insert_at], _KB_CATALOG_BLOCK, *block_ids[insert_at:]]


def upgrade() -> None:
    connection = op.get_bind()
    connection.execute(
        sa.text(
            """
            INSERT INTO tools (id, name, source, is_active)
            SELECT gen_random_uuid(), successor.name, 'system', true
            FROM unnest(CAST(:names AS text[])) AS successor(name)
            WHERE NOT EXISTS (SELECT 1 FROM tools WHERE tools.name = successor.name)
            """
        ),
        {"names": [successor for _retired, successor in _SUCCESSORS]},
    )
    for retired, successor in _SUCCESSORS:
        connection.execute(
            sa.text(
                """
                INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source)
                SELECT assignment.agent_id, successor.id, assignment.config, assignment.is_active,
                       assignment.assignment_source
                FROM agent_tools AS assignment
                JOIN tools AS retired ON retired.id = assignment.tool_id AND retired.name = :retired
                JOIN tools AS successor ON successor.name = :successor AND successor.source = 'system'
                ON CONFLICT (agent_id, tool_id) DO NOTHING
                """
            ),
            {"retired": retired, "successor": successor},
        )

    configs = connection.execute(
        sa.text(
            """
            SELECT config.id, config.agent_id, config.block_ids
            FROM prompt_configs AS config
            WHERE config.configuration_source <> 'system_default'
              AND NOT config.block_ids @> CAST(:block_list AS jsonb)
              AND EXISTS (
                  SELECT 1
                  FROM agent_tools AS assignment
                  JOIN tools ON tools.id = assignment.tool_id AND tools.name = 'list_knowledge_bases'
                  WHERE assignment.agent_id = config.agent_id AND assignment.is_active
              )
              AND NOT EXISTS (
                  SELECT 1 FROM prompt_blocks AS shared
                  WHERE shared.name = :block AND shared.owner_agent_id IS NULL
                    AND shared.is_active AND NOT shared.enabled
              )
            ORDER BY config.id
            """
        ),
        {"block": _KB_CATALOG_BLOCK, "block_list": json.dumps([_KB_CATALOG_BLOCK])},
    ).all()
    for config in configs:
        rows = connection.execute(
            sa.text(
                """
                SELECT DISTINCT ON (name) name, block_type, message, tags
                FROM prompt_blocks
                WHERE is_active AND name = ANY(CAST(:names AS text[]))
                  AND (owner_agent_id = :agent_id OR owner_agent_id IS NULL)
                ORDER BY name, owner_agent_id NULLS LAST
                """
            ),
            {"names": list(config.block_ids), "agent_id": config.agent_id},
        ).all()
        lane_ranks = {
            row.name: _lane_rank(block_type=row.block_type, message=row.message, tags=list(row.tags)) for row in rows
        }
        connection.execute(
            sa.text(
                """
                UPDATE prompt_configs
                SET block_ids = CAST(:block_ids AS jsonb), revision = revision + 1, updated_at = CURRENT_TIMESTAMP
                WHERE id = :id
                """
            ),
            {"id": config.id, "block_ids": json.dumps(_with_kb_catalog(list(config.block_ids), lane_ranks))},
        )

    connection.execute(
        sa.text(
            """
            DELETE FROM agent_tools
            WHERE tool_id IN (SELECT id FROM tools WHERE name = 'list_knowledge_bases')
              AND config->>'_managed_by_kb_capability' = 'true'
            """
        )
    )
    connection.execute(
        sa.text(
            """
            UPDATE tools
            SET configuration = configuration - 'require_approval' - 'approval_timeout',
                updated_at = CURRENT_TIMESTAMP
            WHERE name IN ('write_file', 'edit_file')
              AND source = 'system'
              AND configuration->>'require_approval' = 'true'
            """
        )
    )


def downgrade() -> None:
    # Copied successor assignments and the added catalog block are valid under the previous code, and the
    # retired tools' rows were never removed.
    pass
