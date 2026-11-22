"""Store Agent Lab proposals and accepted-turn receipts with ``reasoning`` instead of ``reasoning_effort``.

A legacy effort ``"none"`` becomes ``{"mode": "disabled"}`` and any other effort ``X`` becomes
``{"mode": "effort", "effort": X}``, the ``ReasoningConfig`` that ``ReasoningConfig.from_effort`` returns. A null
legacy value selects nothing and is removed. The rewritten objects are:

- each Agent Lab recommendation proposal (``conversations.extra_metadata.agent_lab.auto.proposals[*].proposal``):
  ``effective_config.runtime_overrides.reasoning_effort`` becomes ``reasoning``, and a change with path
  ``reasoning_effort`` becomes a change with path ``reasoning`` whose value is that payload without unset fields;
- each accepted-turn receipt request (``conversation_runs.extra_metadata.accepted_request.request``):
  ``reasoning_effort`` becomes ``reasoning``, and in each ``chat_configuration_changes`` entry
  ``from_reasoning_effort`` / ``to_reasoning_effort`` become ``from_reasoning`` / ``to_reasoning``. Receipts hold the
  request as ``model_dump(mode="json")`` writes it, so these payloads carry every field, unset ones as null.

An object that holds a legacy value together with its ``reasoning`` value, a legacy change without its effective
config value, or an effort outside the supported values stops the migration with an error that names the table,
row id and JSON path. Rewritten objects hold no legacy key, so a second run changes nothing.

``backward_compatible = False``: the previous release parses proposal change paths as a closed set without
``reasoning``, so it cannot load an Agent Lab session whose proposals this revision rewrites.

Revision ID: 0364_reasoning_effort_proposals_and_receipts
Revises: 0363_pgvector_iterative_index_scan
Create Date: 2026-11-22
"""

from __future__ import annotations

from collections.abc import Callable
import json
from typing import Any, NamedTuple

from alembic import op
import sqlalchemy as sa

revision = "0364_reasoning_effort_proposals_and_receipts"
down_revision = "0363_pgvector_iterative_index_scan"
branch_labels = None
depends_on = None
backward_compatible = False

BATCH_SIZE = 500
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def reasoning_payload(effort: Any, location: str) -> dict[str, Any]:
    """The ``ReasoningConfig`` payload, without unset fields, that one legacy effort value selects."""
    if not isinstance(effort, str) or effort not in REASONING_EFFORTS:
        raise RuntimeError(f"{location} holds unsupported reasoning_effort {effort!r}")
    return {"mode": "disabled"} if effort == "none" else {"mode": "effort", "effort": effort}


def _dumped_reasoning(effort: Any, location: str) -> dict[str, Any]:
    """The payload as ``ReasoningConfig.model_dump(mode="json")`` writes it: every field, unset ones as null."""
    return {"mode": "omitted", "effort": None, "reasoning_budget_tokens": None} | reasoning_payload(effort, location)


def _member(document: Any, key: str) -> dict[str, Any]:
    """``document[key]`` when both are objects, else an empty object."""
    value = document.get(key) if isinstance(document, dict) else None
    return value if isinstance(value, dict) else {}


def _replace_legacy_key(
    values: dict[str, Any],
    legacy_key: str,
    key: str,
    location: str,
    payload: Callable[[Any, str], dict[str, Any]],
) -> bool:
    """Replace ``values[legacy_key]`` with ``values[key]`` in place; return whether ``values`` changed."""
    if legacy_key not in values:
        return False
    effort = values.pop(legacy_key)
    if effort is None:
        return True
    if values.get(key) is not None:
        raise RuntimeError(f"{location} holds both {key} and {legacy_key}")
    values[key] = payload(effort, f"{location}.{legacy_key}")
    return True


def rewrite_proposals(document: Any, location: str) -> bool:
    proposals = _member(_member(document, "agent_lab"), "auto").get("proposals")
    if not isinstance(proposals, list):
        return False
    changed = False
    for index, stored in enumerate(proposals):
        proposal_location = f"{location}.agent_lab.auto.proposals[{index}].proposal"
        proposal = stored.get("proposal") if isinstance(stored, dict) else None
        if not isinstance(proposal, dict):
            continue
        runtime_overrides = _member(proposal, "effective_config").get("runtime_overrides")
        legacy_effort = runtime_overrides.get("reasoning_effort") if isinstance(runtime_overrides, dict) else None
        if isinstance(runtime_overrides, dict):
            changed = (
                _replace_legacy_key(
                    runtime_overrides,
                    "reasoning_effort",
                    "reasoning",
                    f"{proposal_location}.effective_config.runtime_overrides",
                    reasoning_payload,
                )
                or changed
            )
        for change_index, change in enumerate(proposal.get("changes") or []):
            if not isinstance(change, dict) or change.get("path") != "reasoning_effort":
                continue
            change_location = f"{proposal_location}.changes[{change_index}]"
            if change.get("value") != legacy_effort:
                raise RuntimeError(f"{change_location} reasoning_effort value does not match its effective config")
            change["path"] = "reasoning"
            change["value"] = reasoning_payload(change.get("value"), f"{change_location}.value")
            changed = True
    return changed


def rewrite_receipt(document: Any, location: str) -> bool:
    request = _member(document, "accepted_request").get("request")
    if not isinstance(request, dict):
        return False
    request_location = f"{location}.accepted_request.request"
    changed = _replace_legacy_key(request, "reasoning_effort", "reasoning", request_location, _dumped_reasoning)
    for index, change in enumerate(request.get("chat_configuration_changes") or []):
        if not isinstance(change, dict):
            continue
        change_location = f"{request_location}.chat_configuration_changes[{index}]"
        for side in ("from", "to"):
            changed = (
                _replace_legacy_key(
                    change, f"{side}_reasoning_effort", f"{side}_reasoning", change_location, _dumped_reasoning
                )
                or changed
            )
    return changed


class Target(NamedTuple):
    """Rows of one JSONB column that may hold legacy ``reasoning_effort`` objects, and the rewrite of one row."""

    table: str
    condition: str
    rewrite: Callable[[Any, str], bool]


TARGETS = (
    Target(
        table="conversations",
        condition="""
            jsonb_path_exists(
                extra_metadata, '$.agent_lab.auto.proposals[*].proposal.changes[*] ? (@.path == "reasoning_effort")'
            )
            OR jsonb_path_exists(
                extra_metadata,
                '$.agent_lab.auto.proposals[*].proposal.effective_config.runtime_overrides.reasoning_effort'
            )
        """,
        rewrite=rewrite_proposals,
    ),
    Target(
        table="conversation_runs",
        condition="""
            extra_metadata #> '{accepted_request,request}' ? 'reasoning_effort'
            OR jsonb_path_exists(
                extra_metadata, '$.accepted_request.request.chat_configuration_changes[*].from_reasoning_effort'
            )
            OR jsonb_path_exists(
                extra_metadata, '$.accepted_request.request.chat_configuration_changes[*].to_reasoning_effort'
            )
        """,
        rewrite=rewrite_receipt,
    ),
)


def _rewrite_target(bind: sa.Connection, target: Target) -> None:
    select = sa.text(
        f"""
        SELECT id, extra_metadata::text AS value
        FROM {target.table}
        WHERE id > :after AND ({target.condition})
        ORDER BY id
        LIMIT :limit
        FOR UPDATE
        """
    )
    update = sa.text(f"UPDATE {target.table} SET extra_metadata = CAST(:value AS jsonb) WHERE id = :id")
    after = ""
    while True:
        rows = bind.execute(select, {"after": after, "limit": BATCH_SIZE}).all()
        if not rows:
            return
        updates = []
        for row in rows:
            document = json.loads(row.value)
            if target.rewrite(document, f"{target.table} row {row.id!r} at extra_metadata"):
                updates.append({"id": row.id, "value": json.dumps(document, ensure_ascii=False)})
        if updates:
            bind.execute(update, updates)
        after = rows[-1].id


def upgrade() -> None:
    bind = op.get_bind()
    for target in TARGETS:
        _rewrite_target(bind, target)


def downgrade() -> None:
    # The rewritten objects keep the reasoning shape; they carry the same choice the legacy key did.
    pass
