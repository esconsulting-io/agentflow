"""Migrate saved prompt snapshots to neutral agent defaults.

Revision ID: 0171_neutral_agent_prompt_defaults
Revises: 0170_goal_drift_flagged_event
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Mapping

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0171_neutral_agent_prompt_defaults"
down_revision = "0170_goal_drift_flagged_event"
branch_labels = None
depends_on = None
backward_compatible = False

# Exact discovery-body + persisted-runtime tuples from each distinct version
# reachable from origin/main. Commit prefixes make the allowlist auditable;
# unmerged branch content is intentionally excluded.
_RELEASED_SUB_AGENT_CONTEXT_FINGERPRINTS = frozenset(
    {
        "be0bb13eda450e779e637b4c821cce511307ca6ed83dc4d96323c2bd2353c835",  # 37adcbba
        "52935e2f2b78d0a36643f8c01ced46eb5843470a06615ea046fd6b43f2074309",  # 1560cce1
        "b57b4693f2060b090d38b3c4119a9426f2837630a1d5e46d21bfa76436108fc1",  # 181c7871
        "81674c65b078ab04778e8bd601aad6a3141f510065bc7402096a27943b0bfa20",  # 9e6fec57
        "8858c0f5498d7aa6f3f8c3a12c5f81b608b841c9b216da46a33cbfa284ab2d3f",  # 84bcd63d
        "11b033ad0b7d4791d1651649176ad1ab3f1e0b09b0b5b0b1fbe34a5807f8e45f",  # 30f3bd2d
        "dc58c781c336b69188c6495eef8b92217b692edab1b7ddbba748758f8a0bc288",  # 4c6b403e
        "30ea93be877f4b1ddf959ffd60315f580777086884b958dd1e01d97b2b063090",  # ec2fc39a
        "01a5714dcc9157a8f9b525371e96255b67d607557734b5744749a985e9f68959",  # e5ae8e02
        "9d44e6103a2f57bee850185b3093507670bbff6d49c709ad0f125fd5f6d8e354",  # 49520b3d
        "1850dcd033368e22cf03553b72c291608aeca1218e836a3cc975ef422fdf0a55",  # ddb90b2a
        "3decac368169a0a82195f436acb01043cee88c16317c2f517727077835ebf03b",  # fixture-tool-contract-hardening
    }
)
_RELEASED_SUB_AGENT_OVERVIEW_FINGERPRINTS = frozenset(
    {
        "cfd12c186c6ad8255adfa2d796435bdc5538fa1c24540cb17aaf9df526765820",  # 50c0b3b1
        "39e08d02149cc492eb20d2c18df1c99145e8ae4709b1c13f94f62808fd79ba27",  # 174ab2f1
        "c7cf5db08aec80246e271f7ad9e194c853d67b7451039c418ddbc914a1dd4989",  # 1243dd2d
        "62cb4c596c29aefce508ae91e2b1ad45c1d21cf562e8f09249f64c5086330f4f",  # 700e5336
        "d711830983d09df62fdaf2108d757647368c853343c0f61a6d374406cfbebdd3",  # 9e6fec57
        "74d11c58ac61c69cbafb72cb9067fe2be80d614caec7ebce4a7e5b0a1a18b0b4",  # 8962b738
        "f8d17496246a61f668c42fd9a40da6c4f0ef91c0e7a4aa0b5d68669505938131",  # 4c6b403e
        "d4aa83524b81dd1ba9d65f74f96fa17aa9de1efcf68ec95e90ae32c033108a29",  # 3a2fe63a
        "0d0f8a908f16515e09f17a83c2e579e67770066382316e4d575bdbaf46113974",  # bef69ca7
        "30e2af082cfe5e4c951f5a698dc9e197799153cc8dcbdd51537ef8eecbee917f",  # 0e198026
        "898cd8b9631da4964009ecc4ea6f23bd6a1d3d0e35611215fe7192990537b324",  # 8b221ba2
    }
)
_PROMPT_BLOCK_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


def _prompt_block_fingerprint(row: Mapping[str, Any]) -> str:
    payload = {
        "body": row["body"],
        "message": row["message"],
        "type": row["type"],
        "mode": row["mode"],
        "scope": row["scope"],
        "tags": row["tags"],
        "order": row["order"],
        "ttl": row["ttl"],
        "enabled": row["enabled"],
    }
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode()).hexdigest()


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


def _plan_migration(
    prompt_rows: list[Mapping[str, Any]],
    configs: list[Mapping[str, Any]],
) -> tuple[dict[Any, str | None], dict[Any, list[str]]]:
    row_by_owner_name = {(row["owner_agent_id"], row["name"]): row for row in prompt_rows}
    block_changes: dict[Any, str | None] = {}
    for row in prompt_rows:
        if row["name"] == "instructions":
            block_changes[row["id"]] = "execution_protocol"
        elif row["name"] == "sub_agent_context":
            block_changes[row["id"]] = (
                None if _prompt_block_fingerprint(row) in _RELEASED_SUB_AGENT_CONTEXT_FINGERPRINTS else "instructions"
            )
        elif (
            row["name"] == "sub_agents_overview"
            and _prompt_block_fingerprint(row) in _RELEASED_SUB_AGENT_OVERVIEW_FINGERPRINTS
        ):
            block_changes[row["id"]] = None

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
            if block_id == "instructions":
                row = row_by_owner_name.get((config["agent_id"], block_id)) or row_by_owner_name.get((None, block_id))
                if row is None:
                    raise RuntimeError(
                        f"Prompt config {config['id']} references instructions without an active snapshot"
                    )
                next_ids.append("execution_protocol")
                continue
            if block_id == "sub_agent_context":
                row = row_by_owner_name.get((config["agent_id"], block_id)) or row_by_owner_name.get((None, block_id))
                if row is None:
                    raise RuntimeError(
                        f"Prompt config {config['id']} references sub_agent_context without an active snapshot"
                    )
                replacement = block_changes[row["id"]]
                if replacement is not None:
                    next_ids.append(replacement)
                continue
            if block_id == "sub_agents_overview":
                row = row_by_owner_name.get((config["agent_id"], block_id)) or row_by_owner_name.get((None, block_id))
                if row is not None and row["id"] in block_changes and block_changes[row["id"]] is None:
                    continue
            next_ids.append(block_id)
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
                "SELECT id, name, owner_agent_id, description, message, block_type AS type, mode, scope, "
                'tags, order_index AS "order", ttl, body, enabled FROM prompt_blocks '
                "WHERE is_active = true AND name IN "
                "('instructions', 'execution_protocol', 'sub_agent_context', 'sub_agents_overview') "
                "ORDER BY owner_agent_id NULLS FIRST, name, id"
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
    raise RuntimeError("0171_neutral_agent_prompt_defaults cannot be downgraded without restoring retired prompt data")
