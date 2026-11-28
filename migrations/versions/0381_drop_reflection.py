"""Drop the reflection settings and outcome columns.

Agents no longer run a reflection judge, so the agent settings ``enable_reflection``, ``max_reflection_attempts``,
``reflection_model`` and ``reflection_criteria`` (with ``idx_agents_enable_reflection``), the tenant default
``tenant_config.default_reflection_model``, and the assistant-row outcome columns
``conversation_parts.reflection_forced_final`` and ``reflection_rejected_count`` (with
``idx_cp_reflection_forced_final``) are dropped. Stored conversations keep loading: reflection details in
``extra_metadata`` stay as written, and drafts stored as ``pending_reflection`` stay private.

Stored run settings that the runtime still validates drop their ``enable_reflection`` choice first:

- evaluation ``evaluation_runs.judge_request_overrides`` and ``evaluation_candidate_attempts.request_overrides``;
- in Agent Lab session ``conversations.extra_metadata.agent_lab``: each ``candidates[*].runtime_defaults`` and
  ``candidates[*].runtime_overrides``, ``source_seed.source_runtime_defaults``, ``evaluation_source.runtime_overrides``
  and each stored recommendation's ``proposal.effective_config.runtime_overrides``. A recommendation's
  ``enable_reflection`` change is dropped, and a recommendation left with no change is dropped;
- in Agent Lab message ``conversation_parts.extra_metadata`` (``agent_lab_event = 'message'``): each
  ``responses[*].runtime_overrides`` and ``responses[*].effective_config.runtime_overrides``.

Saved evaluation configurations hash their agent rows, so each ``evaluation_runs.agent_configuration`` drops the
reflection settings from ``definition.agents[*]`` and re-hashes ``fingerprint`` from the definition before the drop:
run again, adopt and Improve in Lab keep accepting it. Agent Lab source fingerprints also hash the deployed prompt
registry, which a migration cannot read, so Lab sessions and Lab-linked runs started before this release must be
restarted, as after any prompt change.

Downgrade recreates the columns and indexes with their previous definitions, but empty: agents come back with
reflection off and the default of three attempts, and no outcome or model value is restored.

``backward_compatible = False``: the previous release reads and writes these columns.

Revision ID: 0381_drop_reflection
Revises: 0383_decision_models
Create Date: 2026-11-28
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from alembic import op
import sqlalchemy as sa

revision = "0381_drop_reflection"
down_revision = "0383_decision_models"
branch_labels = None
depends_on = None
backward_compatible = False


BATCH_SIZE = 500
_SETTING = "enable_reflection"
_AGENT_COLUMNS = ("enable_reflection", "max_reflection_attempts", "reflection_model", "reflection_criteria")


def _drop_setting(container: Any, key: str) -> bool:
    """Remove the reflection choice from the object at ``container[key]``; return whether it changed."""
    values = container.get(key) if isinstance(container, dict) else None
    if not isinstance(values, dict) or _SETTING not in values:
        return False
    del values[_SETTING]
    return True


def _drop_proposal_setting(stored: Any) -> tuple[bool, bool]:
    """Remove the reflection change and choice from one stored recommendation; return (changed, keep)."""
    proposal = stored.get("proposal") if isinstance(stored, dict) else None
    if not isinstance(proposal, dict):
        return False, True
    changed = _drop_setting(proposal.get("effective_config"), "runtime_overrides")
    changes = proposal.get("changes")
    if isinstance(changes, list):
        kept = [change for change in changes if not (isinstance(change, dict) and change.get("path") == _SETTING)]
        if len(kept) != len(changes):
            if not kept:
                return True, False
            proposal["changes"] = kept
            changed = True
    return changed, True


def rewrite_agent_lab_session(document: Any) -> bool:
    lab = document.get("agent_lab") if isinstance(document, dict) else None
    if not isinstance(lab, dict):
        return False
    changed = False
    for candidate in lab.get("candidates") or []:
        changed = _drop_setting(candidate, "runtime_defaults") or changed
        changed = _drop_setting(candidate, "runtime_overrides") or changed
    changed = _drop_setting(lab.get("source_seed"), "source_runtime_defaults") or changed
    changed = _drop_setting(lab.get("evaluation_source"), "runtime_overrides") or changed
    auto = lab.get("auto")
    proposals = auto.get("proposals") if isinstance(auto, dict) else None
    if isinstance(proposals, list):
        kept = []
        for stored in proposals:
            proposal_changed, keep = _drop_proposal_setting(stored)
            changed = proposal_changed or changed
            if keep:
                kept.append(stored)
        auto["proposals"] = kept
    return changed


def rewrite_agent_lab_message(document: Any) -> bool:
    responses = document.get("responses") if isinstance(document, dict) else None
    changed = False
    for response in responses if isinstance(responses, list) else []:
        changed = _drop_setting(response, "runtime_overrides") or changed
        effective_config = response.get("effective_config") if isinstance(response, dict) else None
        changed = _drop_setting(effective_config, "runtime_overrides") or changed
    return changed


_JSON_TARGETS = (
    (
        "conversations",
        "extra_metadata ? 'agent_lab' AND position('\"enable_reflection\"' IN extra_metadata::text) > 0",
        rewrite_agent_lab_session,
    ),
    (
        "conversation_parts",
        "extra_metadata->>'agent_lab_event' = 'message' "
        "AND position('\"enable_reflection\"' IN extra_metadata::text) > 0",
        rewrite_agent_lab_message,
    ),
)


def _rewrite_json(bind: sa.Connection, table: str, column: str, condition: str, rewrite: Any) -> None:
    select = sa.text(
        f"SELECT id, {column}::text AS value FROM {table} WHERE id > :after AND ({condition}) "
        "ORDER BY id LIMIT :limit FOR UPDATE"
    )
    update = sa.text(f"UPDATE {table} SET {column} = CAST(:value AS jsonb) WHERE id = :id")
    after = ""
    while True:
        rows = bind.execute(select, {"after": after, "limit": BATCH_SIZE}).all()
        if not rows:
            return
        updates = []
        for row in rows:
            document = json.loads(row.value)
            if rewrite(document):
                updates.append({"id": row.id, "value": json.dumps(document, ensure_ascii=False)})
        if updates:
            bind.execute(update, updates)
        after = rows[-1].id


def _definition_fingerprint(definition: dict[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(definition, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def rewrite_saved_configuration(document: dict[str, Any]) -> bool:
    """Drop the reflection settings from a saved configuration's agents and re-hash its definition."""
    definition = document["definition"]
    if _definition_fingerprint(definition) != document["fingerprint"]:
        raise RuntimeError("A saved evaluation configuration does not hash to its stored fingerprint")
    changed = False
    for agent in definition["agents"]:
        for column in _AGENT_COLUMNS:
            if column in agent:
                del agent[column]
                changed = True
    if changed:
        document["fingerprint"] = _definition_fingerprint(definition)
    return changed


_SAVED_CONFIGURATION_CONDITION = (
    "agent_configuration IS NOT NULL AND EXISTS (SELECT 1 FROM jsonb_array_elements("
    "agent_configuration->'definition'->'agents') agent WHERE agent ?| ARRAY["
    + ",".join(f"'{column}'" for column in _AGENT_COLUMNS)
    + "])"
)


def upgrade() -> None:
    bind = op.get_bind()
    for table, column in (
        ("evaluation_runs", "judge_request_overrides"),
        ("evaluation_candidate_attempts", "request_overrides"),
    ):
        op.execute(sa.text(f"UPDATE {table} SET {column} = {column} - '{_SETTING}' WHERE {column} ? '{_SETTING}'"))
    for table, condition, rewrite in _JSON_TARGETS:
        _rewrite_json(bind, table, "extra_metadata", condition, rewrite)
    _rewrite_json(
        bind, "evaluation_runs", "agent_configuration", _SAVED_CONFIGURATION_CONDITION, rewrite_saved_configuration
    )
    op.execute(sa.text("DROP INDEX IF EXISTS idx_agents_enable_reflection"))
    op.execute(sa.text("DROP INDEX IF EXISTS idx_cp_reflection_forced_final"))
    for column in ("enable_reflection", "max_reflection_attempts", "reflection_model", "reflection_criteria"):
        op.execute(sa.text(f"ALTER TABLE agents DROP COLUMN IF EXISTS {column}"))
    for column in ("reflection_forced_final", "reflection_rejected_count"):
        op.execute(sa.text(f"ALTER TABLE conversation_parts DROP COLUMN IF EXISTS {column}"))
    op.execute(sa.text("ALTER TABLE tenant_config DROP COLUMN IF EXISTS default_reflection_model"))


def downgrade() -> None:
    op.add_column(
        "agents", sa.Column("enable_reflection", sa.Boolean(), nullable=False, server_default=sa.text("false"))
    )
    op.add_column("agents", sa.Column("max_reflection_attempts", sa.Integer(), nullable=False, server_default="3"))
    op.add_column("agents", sa.Column("reflection_model", sa.String(length=255), nullable=True))
    op.add_column("agents", sa.Column("reflection_criteria", sa.Text(), nullable=True))
    op.create_index("idx_agents_enable_reflection", "agents", ["enable_reflection"])
    op.add_column("conversation_parts", sa.Column("reflection_forced_final", sa.Boolean(), nullable=True))
    op.add_column("conversation_parts", sa.Column("reflection_rejected_count", sa.Integer(), nullable=True))
    op.create_index(
        "idx_cp_reflection_forced_final",
        "conversation_parts",
        ["conversation_id", "seq"],
        postgresql_where=sa.text("reflection_forced_final IS TRUE"),
    )
    op.add_column("tenant_config", sa.Column("default_reflection_model", sa.String(length=255), nullable=True))
