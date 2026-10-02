"""Move user-chosen conversation-link tool assignments onto the current_conversation block.

Revision ID: 0250_retire_conversation_link_tool
Revises: 0249_canonicalize_kb_resource_bindings
Create Date: 2026-10-01

``get_current_conversation_link`` is retired in code in favor of the
conversation-scoped ``current_conversation`` prompt block. Boot-time tool sync
already deactivates the ``tools`` row and deletes ``system_default``
assignments; it deliberately leaves user-owned assignments in place. For every
agent with a user-owned assignment, this migration selects the block in that
agent's authored (non-``system_default``) prompt configurations, then deletes
the assignment. ``system_default`` configurations are recomposed from code
defaults at boot, and ``tools`` rows are never deleted.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0250_retire_conversation_link_tool"
down_revision = "0249_canonicalize_kb_resource_bindings"
branch_labels = None
depends_on = None

_RETIRED_TOOL_NAME = "get_current_conversation_link"
_BLOCK_ID = "current_conversation"
# Code agents the block registration targets at this revision. User-created
# agents (is_system_agent = false) are targeted by every configurable block.
_BLOCK_SYSTEM_AGENT_NAMES = (
    "MainAgent",
    "DefaultSubAgent",
    "ResearchAgent",
    "SlackAgent",
    "ArtifactAuthorAgent",
)


def _block_ids_with_current_conversation(config: Mapping[str, Any], user_lane_block_ids: set[str]) -> list[str] | None:
    block_ids = config["block_ids"]
    if not isinstance(block_ids, list) or not all(isinstance(block_id, str) for block_id in block_ids):
        raise RuntimeError(f"Malformed prompt config {config['id']}: block_ids must be a string array")
    if _BLOCK_ID in block_ids:
        return None
    # The block sorts last in the system conversation-context lane, so it goes
    # ahead of the first selected user-message block to keep lane order valid.
    insert_at = next(
        (index for index, block_id in enumerate(block_ids) if block_id in user_lane_block_ids),
        len(block_ids),
    )
    return [*block_ids[:insert_at], _BLOCK_ID, *block_ids[insert_at:]]


def _user_lane_block_ids(bind: sa.engine.Connection, agent_id: str) -> set[str]:
    """Return DB block names that render in a user message for this agent (agent-owned shadows win)."""
    rows = bind.execute(
        sa.text(
            "SELECT DISTINCT ON (name) name, message FROM prompt_blocks "
            "WHERE is_active = true AND (owner_agent_id IS NULL OR owner_agent_id = :agent_id) "
            "ORDER BY name, owner_agent_id NULLS LAST"
        ),
        {"agent_id": agent_id},
    ).mappings()
    return {row["name"] for row in rows if row["message"] == "user"}


def upgrade() -> None:
    bind = op.get_bind()
    assignments = (
        bind.execute(
            sa.text(
                "SELECT agent_tools.agent_id, agent_tools.tool_id, agents.name, agents.is_system_agent "
                "FROM agent_tools "
                "JOIN tools ON tools.id = agent_tools.tool_id "
                "JOIN agents ON agents.id = agent_tools.agent_id "
                "WHERE tools.name = :tool_name AND agent_tools.assignment_source = 'user' "
                "ORDER BY agent_tools.agent_id"
            ),
            {"tool_name": _RETIRED_TOOL_NAME},
        )
        .mappings()
        .all()
    )
    for assignment in assignments:
        agent_id = assignment["agent_id"]
        if not assignment["is_system_agent"] or assignment["name"] in _BLOCK_SYSTEM_AGENT_NAMES:
            user_lane_block_ids = _user_lane_block_ids(bind, agent_id)
            configs = (
                bind.execute(
                    sa.text(
                        "SELECT id, block_ids FROM prompt_configs "
                        "WHERE agent_id = :agent_id AND configuration_source <> 'system_default' ORDER BY id"
                    ),
                    {"agent_id": agent_id},
                )
                .mappings()
                .all()
            )
            for config in configs:
                block_ids = _block_ids_with_current_conversation(config, user_lane_block_ids)
                if block_ids is None:
                    continue
                bind.execute(
                    sa.text(
                        "UPDATE prompt_configs SET block_ids = :block_ids, revision = revision + 1, "
                        "updated_at = NOW() WHERE id = :id"
                    ).bindparams(sa.bindparam("block_ids", type_=JSONB)),
                    {"id": config["id"], "block_ids": block_ids},
                )
        bind.execute(
            sa.text("DELETE FROM agent_tools WHERE agent_id = :agent_id AND tool_id = :tool_id"),
            {"agent_id": agent_id, "tool_id": assignment["tool_id"]},
        )


def downgrade() -> None:
    # The retired tool no longer exists in code, so restoring its assignments
    # would only re-create inert rows; the block selections remain valid.
    pass
