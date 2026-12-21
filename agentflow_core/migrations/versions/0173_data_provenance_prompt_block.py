"""Rename the context model prompt block to data provenance.

Revision ID: 0173_data_provenance_prompt_block
Revises: 0172_agent_reflection_model
"""

from __future__ import annotations

from typing import Any, Mapping

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0173_data_provenance_prompt_block"
down_revision = "0172_agent_reflection_model"
branch_labels = None
depends_on = None
backward_compatible = False

_OLD_NAME = "context_model"
_NEW_NAME = "data_provenance"


def _renamed_block_ids(config: Mapping[str, Any]) -> list[str] | None:
    block_ids = config["block_ids"]
    if not isinstance(block_ids, list) or not all(isinstance(block_id, str) for block_id in block_ids):
        raise RuntimeError(f"Malformed prompt config {config['id']}: block_ids must be a string array")
    renamed = [_NEW_NAME if block_id == _OLD_NAME else block_id for block_id in block_ids]
    if len(renamed) != len(set(renamed)):
        raise RuntimeError(f"Prompt config {config['id']} would contain duplicate block ids after migration")
    return renamed if renamed != block_ids else None


def upgrade() -> None:
    bind = op.get_bind()
    collisions = bind.execute(
        sa.text(
            "SELECT owner_agent_id FROM prompt_blocks "
            "WHERE is_active = true AND name IN (:old_name, :new_name) "
            "GROUP BY owner_agent_id HAVING count(*) > 1"
        ),
        {"old_name": _OLD_NAME, "new_name": _NEW_NAME},
    ).all()
    if collisions:
        raise RuntimeError("Cannot rename context_model: an active data_provenance block already exists")

    cross_scope_collisions = bind.execute(
        sa.text(
            "SELECT owned.owner_agent_id FROM prompt_blocks AS shared "
            "JOIN prompt_blocks AS owned ON owned.owner_agent_id IS NOT NULL "
            "WHERE shared.is_active = true AND shared.owner_agent_id IS NULL AND owned.is_active = true AND "
            "((shared.name = :old_name AND owned.name = :new_name) OR "
            "(shared.name = :new_name AND owned.name = :old_name)) LIMIT 1"
        ),
        {"old_name": _OLD_NAME, "new_name": _NEW_NAME},
    ).first()
    if cross_scope_collisions:
        raise RuntimeError(
            "Cannot rename context_model: shared and agent-owned blocks would shadow each other as data_provenance"
        )

    bind.execute(
        sa.text(
            "UPDATE prompt_blocks SET name = :new_name, revision = revision + 1, updated_at = NOW() "
            "WHERE is_active = true AND name = :old_name"
        ),
        {"old_name": _OLD_NAME, "new_name": _NEW_NAME},
    )

    configs = bind.execute(sa.text("SELECT id, block_ids FROM prompt_configs ORDER BY id")).mappings().all()
    for config in configs:
        block_ids = _renamed_block_ids(config)
        if block_ids is None:
            continue
        bind.execute(
            sa.text(
                "UPDATE prompt_configs SET block_ids = :block_ids, revision = revision + 1, updated_at = NOW() "
                "WHERE id = :id"
            ).bindparams(sa.bindparam("block_ids", type_=JSONB)),
            {"id": config["id"], "block_ids": block_ids},
        )


def downgrade() -> None:
    raise RuntimeError("0173_data_provenance_prompt_block cannot be downgraded without restoring renamed prompt data")
