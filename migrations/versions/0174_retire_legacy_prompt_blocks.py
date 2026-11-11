"""Migrate selected legacy prompt imports and retire released defaults.

Revision ID: 0174_retire_legacy_prompt_blocks
Revises: 0173_data_provenance_prompt_block
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Mapping

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0174_retire_legacy_prompt_blocks"
down_revision = "0173_data_provenance_prompt_block"
branch_labels = None
depends_on = None
backward_compatible = False

_LEGACY_SYSTEM_PROMPT = "legacy_system_prompt"
_LEGACY_CUSTOM_INSTRUCTIONS = "legacy_custom_instructions"
_LEGACY_BLOCK_NAMES = frozenset({_LEGACY_SYSTEM_PROMPT, _LEGACY_CUSTOM_INSTRUCTIONS})
_PROMPT_BLOCK_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]*$")

# Exact imported system-prompt bodies produced by the only release-reachable
# legacy materialization path (410a50e). User-authored system prompts are
# preserved separately below. Unknown system-owned content must stop the
# migration rather than be mistaken for a disposable framework default.
_RELEASED_SYSTEM_PROMPT_FINGERPRINTS: Mapping[str, frozenset[str]] = {
    "DefaultSubAgent": frozenset({"016eeb35187b9ec71fa2946ffc0af9eade7978ea7d9fb9556bbd3174b191c8da"}),
    "EmailsAgent": frozenset({"259ce78d56f0ab22f3888fa2760c56364fcd07872a2bd1aa30e802f383680de5"}),
    "MeetingsAgent": frozenset({"6e1fa9137cde58f2ab16d4dee2b0f34307411abd51ff5d3b149ce491963d5881"}),
    "ModelCouncilAgent": frozenset({"f636b9aaca4bead204c453411ca3df7b34e08e55eecebb30f3203467938c5c6a"}),
    "RecordsAgent": frozenset({"b6b910752787499032c006bc7c1ed6bb647b5fab263ef9e629cecb491f3ab6c3"}),
    "ResearchAgent": frozenset({"403d902c852b62ffdf9e5ef3c6eb516725b5be9e4db0936514b8b17c8023669b"}),
    "SlackAgent": frozenset({"8575dfd6a78b000188cae611acdfea9e6df484574a37d80616f7c9949b9d028a"}),
    "SnowflakeAgent": frozenset({"db687f0dc176998bee0465d8b853bea7f6a6d739837f1e52a9baa1e5b2e479d2"}),
    "TasksAgent": frozenset({"5daa13b2e9f38425dc8f547fd063690b575792e8e1739252ab6a3f7cce370014"}),
}


def _validated_block_ids(config: Mapping[str, Any]) -> list[str]:
    block_ids = config["block_ids"]
    if not isinstance(block_ids, list) or not all(isinstance(block_id, str) for block_id in block_ids):
        raise RuntimeError(f"Malformed prompt config {config['id']}: block_ids must be a string array")
    invalid = [block_id for block_id in block_ids if _PROMPT_BLOCK_NAME_RE.fullmatch(block_id) is None]
    if invalid:
        raise RuntimeError(f"Malformed prompt config {config['id']}: invalid block id {invalid[0]!r}")
    if len(block_ids) != len(set(block_ids)):
        raise RuntimeError(f"Malformed prompt config {config['id']}: block_ids contains duplicates")
    return block_ids


def _released_system_prompt_fingerprint(row: Mapping[str, Any]) -> str:
    body = row["body"]
    if not isinstance(body, str) or not body:
        raise RuntimeError(f"Legacy system prompt block {row['id']} has no body")
    return hashlib.sha256(body.encode()).hexdigest()


def _system_prompt_is_released_default(row: Mapping[str, Any]) -> bool:
    owner_agent_name = row["owner_agent_name"]
    if not isinstance(owner_agent_name, str):
        return False
    return _released_system_prompt_fingerprint(row) in _RELEASED_SYSTEM_PROMPT_FINGERPRINTS.get(
        owner_agent_name, frozenset()
    )


def _plan_migration(
    prompt_rows: list[Mapping[str, Any]],
    configs: list[Mapping[str, Any]],
) -> tuple[dict[Any, str | None], dict[Any, list[str]]]:
    row_by_owner_name = {
        (row["owner_agent_id"], row["name"]): row for row in prompt_rows if row["name"] in _LEGACY_BLOCK_NAMES
    }
    block_changes: dict[Any, str | None] = {}
    for row in prompt_rows:
        if row["name"] not in _LEGACY_BLOCK_NAMES:
            continue
        if row["owner_agent_id"] is None or not row["owner_exists"]:
            raise RuntimeError(f"Legacy prompt block {row['id']} has no owning agent")
        if row["name"] == _LEGACY_SYSTEM_PROMPT and row["is_system_agent"]:
            if not _system_prompt_is_released_default(row):
                raise RuntimeError(
                    f"Legacy system prompt block {row['id']} for system agent {row['owner_agent_name']!r} "
                    "does not match a released framework default"
                )
            block_changes[row["id"]] = None
        elif row["name"] == _LEGACY_SYSTEM_PROMPT:
            block_changes[row["id"]] = "role"
        else:
            block_changes[row["id"]] = "instructions"

    future_names: dict[tuple[Any, str], Any] = {}
    for row in prompt_rows:
        future_name = block_changes.get(row["id"], row["name"])
        if future_name is None:
            continue
        key = (row["owner_agent_id"], future_name)
        if key in future_names:
            raise RuntimeError(
                f"Prompt block rename collision for owner {row['owner_agent_id']!r} and name {future_name!r}"
            )
        future_names[key] = row["id"]

    config_changes: dict[Any, list[str]] = {}
    for config in configs:
        next_ids: list[str] = []
        for block_id in _validated_block_ids(config):
            if block_id not in _LEGACY_BLOCK_NAMES:
                next_ids.append(block_id)
                continue
            row = row_by_owner_name.get((config["agent_id"], block_id))
            if row is None:
                raise RuntimeError(
                    f"Prompt config {config['id']} references {block_id!r} without an active agent-owned block"
                )
            replacement = block_changes[row["id"]]
            if replacement is not None:
                next_ids.append(replacement)
        if len(next_ids) != len(set(next_ids)):
            raise RuntimeError(f"Prompt config {config['id']} would contain duplicate block ids after migration")
        if next_ids != config["block_ids"]:
            config_changes[config["id"]] = next_ids
    return block_changes, config_changes


def upgrade() -> None:
    bind = op.get_bind()
    prompt_rows = (
        bind.execute(
            sa.text(
                "SELECT block.id, block.name, block.owner_agent_id, block.body, agent.name AS owner_agent_name, "
                "COALESCE(agent.is_system_agent, false) AS is_system_agent, agent.id IS NOT NULL AS owner_exists "
                "FROM prompt_blocks AS block LEFT JOIN agents AS agent ON agent.id = block.owner_agent_id "
                "WHERE block.is_active = true AND block.name IN "
                "('legacy_system_prompt', 'legacy_custom_instructions', 'role', 'instructions') "
                "ORDER BY block.owner_agent_id NULLS FIRST, block.name, block.id"
            )
        )
        .mappings()
        .all()
    )
    configs = bind.execute(sa.text("SELECT id, agent_id, block_ids FROM prompt_configs ORDER BY id")).mappings().all()
    block_changes, config_changes = _plan_migration(prompt_rows, configs)

    for row in prompt_rows:
        if row["id"] not in block_changes:
            continue
        next_name = block_changes[row["id"]]
        if next_name is None:
            bind.execute(
                sa.text(
                    "UPDATE prompt_blocks SET is_active = false, enabled = false, revision = revision + 1, "
                    "updated_at = NOW() WHERE id = :id"
                ),
                {"id": row["id"]},
            )
        else:
            bind.execute(
                sa.text(
                    "UPDATE prompt_blocks SET name = :name, revision = revision + 1, updated_at = NOW() WHERE id = :id"
                ),
                {"id": row["id"], "name": next_name},
            )
    for config_id, block_ids in config_changes.items():
        bind.execute(
            sa.text(
                "UPDATE prompt_configs SET block_ids = :block_ids, revision = revision + 1, updated_at = NOW() "
                "WHERE id = :id"
            ).bindparams(sa.bindparam("block_ids", type_=JSONB)),
            {"id": config_id, "block_ids": block_ids},
        )


def downgrade() -> None:
    raise RuntimeError("0174_retire_legacy_prompt_blocks cannot be downgraded without restoring retired prompt data")
