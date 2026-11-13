"""Store each live reasoning choice as ``reasoning`` instead of the legacy ``reasoning_effort``.

A JSON object that holds ``reasoning_effort`` gets the equal ``ReasoningConfig`` payload under ``reasoning``:
``"none"`` becomes ``{"mode": "disabled"}`` and any other effort ``X`` becomes ``{"mode": "effort", "effort": X}``.
A null ``reasoning_effort`` selects nothing and is removed. The rewritten objects are:

- ``agents.llm_config``;
- in Agent Lab session ``conversations.extra_metadata.agent_lab``: each ``candidates[*].runtime_defaults`` and
  ``candidates[*].runtime_overrides``, ``source_seed.source_runtime_defaults`` and
  ``evaluation_source.runtime_overrides``;
- in Agent Lab message ``conversation_parts.extra_metadata`` (``agent_lab_event = 'message'``): each
  ``responses[*].runtime_overrides`` and ``responses[*].effective_config.runtime_overrides``;
- in Agent Lab recommendation evidence ``conversation_parts.content`` (``agent_lab_event =
  'recommendation_evidence'``, a JSON document): ``current_agent_config.llm_config`` and
  ``evaluation_context.runtime_overrides``.

An object that holds a ``reasoning_effort`` value together with a ``reasoning`` value, or an effort outside the
supported values, stops the migration with an error that names the table, row id and JSON path. Rewritten objects
hold no ``reasoning_effort``, so a second run changes nothing.

Left unchanged:

- Agent Lab recommendation proposals (``agent_lab.auto.proposals``). ``AgentLabChangePath`` has no ``reasoning``
  path, and approval reads the proposed effort back from the stored ``effective_config.runtime_overrides``.
- History that no reader re-validates as reasoning input: evaluation run configuration snapshots and their
  fingerprints, chat-configuration system events, execution metrics, LLM usage events and request snapshots, and
  tool-call input data.

``backward_compatible = True``: the previous release reads ``reasoning`` wherever this revision writes it: agent
``llm_config`` (``configured_llm_reasoning``), every ``AgentRuntimeOverrides`` record, Agent Lab effective configs and
evaluation sources (``reasoning_effort_as_reasoning``), and recommendation evidence.

Revision ID: 0342_reasoning_config_canonical
Revises: 0341_guardrail_execution_controls
Create Date: 2026-11-12
"""

from __future__ import annotations

from collections.abc import Callable
import json
from typing import Any, NamedTuple

from alembic import op
import sqlalchemy as sa

revision = "0342_reasoning_config_canonical"
down_revision = "0341_guardrail_execution_controls"
branch_labels = None
depends_on = None
backward_compatible = True

BATCH_SIZE = 500
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def canonical_reasoning(values: dict[str, Any], location: str) -> dict[str, Any] | None:
    """``values`` with ``reasoning_effort`` replaced by its ``reasoning`` payload, or ``None`` without that key."""
    if "reasoning_effort" not in values:
        return None
    effort = values["reasoning_effort"]
    canonical = {key: value for key, value in values.items() if key != "reasoning_effort"}
    if effort is None:
        return canonical
    if values.get("reasoning") is not None:
        raise RuntimeError(f"{location} holds both reasoning and reasoning_effort")
    if not isinstance(effort, str) or effort not in REASONING_EFFORTS:
        raise RuntimeError(f"{location} holds unsupported reasoning_effort {effort!r}")
    canonical["reasoning"] = {"mode": "disabled"} if effort == "none" else {"mode": "effort", "effort": effort}
    return canonical


def _rewrite_member(container: Any, key: str, location: str) -> bool:
    """Canonicalize the object at ``container[key]`` in place; return whether it changed."""
    if not isinstance(container, dict) or not isinstance(container.get(key), dict):
        return False
    canonical = canonical_reasoning(container[key], f"{location}.{key}")
    if canonical is None:
        return False
    container[key] = canonical
    return True


def _rewrite_list_members(items: Any, keys: tuple[str, ...], location: str) -> bool:
    if not isinstance(items, list):
        return False
    changed = False
    for index, item in enumerate(items):
        for key in keys:
            changed = _rewrite_member(item, key, f"{location}[{index}]") or changed
    return changed


def rewrite_agent_llm_config(document: Any, location: str) -> set[str]:
    if not isinstance(document, dict):
        return set()
    canonical = canonical_reasoning(document, location)
    if canonical is None:
        return set()
    document.clear()
    document.update(canonical)
    return {"agent_llm_config"}


def rewrite_agent_lab_session(document: Any, location: str) -> set[str]:
    lab = document.get("agent_lab") if isinstance(document, dict) else None
    if not isinstance(lab, dict):
        return set()
    location = f"{location}.agent_lab"
    changed: set[str] = set()
    if _rewrite_list_members(
        lab.get("candidates"), ("runtime_defaults", "runtime_overrides"), f"{location}.candidates"
    ):
        changed.add("agent_lab_candidates")
    if _rewrite_member(lab.get("source_seed"), "source_runtime_defaults", f"{location}.source_seed"):
        changed.add("agent_lab_source_seed")
    if _rewrite_member(lab.get("evaluation_source"), "runtime_overrides", f"{location}.evaluation_source"):
        changed.add("agent_lab_evaluation_source")
    return changed


def rewrite_agent_lab_message(document: Any, location: str) -> set[str]:
    responses = document.get("responses") if isinstance(document, dict) else None
    if not isinstance(responses, list):
        return set()
    changed = False
    for index, response in enumerate(responses):
        response_location = f"{location}.responses[{index}]"
        changed = _rewrite_member(response, "runtime_overrides", response_location) or changed
        effective_config = response.get("effective_config") if isinstance(response, dict) else None
        changed = (
            _rewrite_member(effective_config, "runtime_overrides", f"{response_location}.effective_config") or changed
        )
    return {"agent_lab_message_responses"} if changed else set()


def rewrite_agent_lab_recommendation_evidence(document: Any, location: str) -> set[str]:
    if not isinstance(document, dict):
        return set()
    changed = _rewrite_member(document.get("current_agent_config"), "llm_config", f"{location}.current_agent_config")
    changed = (
        _rewrite_member(document.get("evaluation_context"), "runtime_overrides", f"{location}.evaluation_context")
        or changed
    )
    return {"agent_lab_recommendation_evidence"} if changed else set()


class Target(NamedTuple):
    """Rows of one column that may hold legacy ``reasoning_effort`` objects, and the rewrite of one decoded row."""

    table: str
    column: str
    column_type: str
    condition: str
    rewrite: Callable[[Any, str], set[str]]


TARGETS = (
    Target(
        table="agents",
        column="llm_config",
        column_type="json",
        condition="llm_config::jsonb ? 'reasoning_effort'",
        rewrite=rewrite_agent_llm_config,
    ),
    Target(
        table="conversations",
        column="extra_metadata",
        column_type="jsonb",
        condition="""
            jsonb_path_exists(extra_metadata, '$.agent_lab.candidates[*].runtime_defaults.reasoning_effort')
            OR jsonb_path_exists(extra_metadata, '$.agent_lab.candidates[*].runtime_overrides.reasoning_effort')
            OR jsonb_path_exists(extra_metadata, '$.agent_lab.source_seed.source_runtime_defaults.reasoning_effort')
            OR jsonb_path_exists(extra_metadata, '$.agent_lab.evaluation_source.runtime_overrides.reasoning_effort')
        """,
        rewrite=rewrite_agent_lab_session,
    ),
    Target(
        table="conversation_parts",
        column="extra_metadata",
        column_type="jsonb",
        condition="""
            extra_metadata->>'agent_lab_event' = 'message'
            AND (
            jsonb_path_exists(extra_metadata, '$.responses[*].runtime_overrides.reasoning_effort')
            OR jsonb_path_exists(extra_metadata, '$.responses[*].effective_config.runtime_overrides.reasoning_effort')
            )
        """,
        rewrite=rewrite_agent_lab_message,
    ),
    Target(
        table="conversation_parts",
        column="content",
        column_type="text",
        condition="""
            extra_metadata->>'agent_lab_event' = 'recommendation_evidence'
            AND content LIKE '%"reasoning_effort"%'
        """,
        rewrite=rewrite_agent_lab_recommendation_evidence,
    ),
)


def encode(target: Target, document: Any) -> str:
    if target.column_type == "text":
        # Recommendation evidence is stored as compact pydantic JSON.
        return json.dumps(document, separators=(",", ":"), ensure_ascii=False)
    return json.dumps(document, ensure_ascii=False)


def decode(target: Target, row_id: str, value: str) -> Any:
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{target.table} row {row_id!r} {target.column} is not valid JSON: {exc}") from exc


def location(target: Target, row_id: str) -> str:
    return f"{target.table} row {row_id!r} at {target.column}"


def _rewrite_target(bind: sa.Connection, target: Target) -> None:
    select = sa.text(
        f"""
        SELECT id, {target.column}::text AS value
        FROM {target.table}
        WHERE id > :after AND ({target.condition})
        ORDER BY id
        LIMIT :limit
        FOR UPDATE
        """
    )
    update = sa.text(f"UPDATE {target.table} SET {target.column} = CAST(:value AS {target.column_type}) WHERE id = :id")
    after = ""
    while True:
        rows = bind.execute(select, {"after": after, "limit": BATCH_SIZE}).all()
        if not rows:
            return
        updates = []
        for row in rows:
            document = decode(target, row.id, row.value)
            if target.rewrite(document, location(target, row.id)):
                updates.append({"id": row.id, "value": encode(target, document)})
        if updates:
            bind.execute(update, updates)
        after = rows[-1].id


def upgrade() -> None:
    bind = op.get_bind()
    for target in TARGETS:
        _rewrite_target(bind, target)


def downgrade() -> None:
    # The rewritten ``reasoning`` objects carry the same choice, and the release before this revision reads them.
    pass
