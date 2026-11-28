"""Frozen steps shared by the model-retirement revisions: move every saved model choice off a retired id.

A retirement revision declares a :class:`ModelRetirement` and calls :func:`retire_models`, which moves each saved
choice that a run dispatches from a retired id to its replacement:

- ``agents.llm_config.model`` and, in schemas before 0381_drop_reflection, ``agents.reflection_model`` (agents and
  sub-agents);
- ``tenant_config.default_model``, ``tenant_config.default_reflection_model`` before 0381_drop_reflection, and every
  ``tenant_config.llm_helper_models`` value;
- ``guardrails.model`` and ``agent_guardrails.model``;
- every value in a tool's workspace argument locks (``tools.configuration.locked_arguments``) that is a retired id;
- in Agent Lab sessions (``conversations.extra_metadata.agent_lab``): each ``candidates[*].runtime_defaults`` and
  ``candidates[*].runtime_overrides``, ``source_seed.source_runtime_defaults`` and
  ``evaluation_source.runtime_overrides``.

A moved ``llm_config`` or Lab runtime object drops every sampling parameter, and a reasoning choice that its
replacement does not accept (a mode outside ``accepted_reasoning_modes`` or an effort outside ``supported_efforts``).
A dropped reasoning choice leaves the run on its model's default effort.

A locked argument is moved by its value: stored locks carry no argument type, and a provider-qualified retired model
id validates only as a model argument, so every locked value equal to a retired id is a locked model.

Each replacement is added to ``tenant_config.llm_enabled_models`` when that list held one of the ids it replaces or a
choice moved to it, and to a non-deleted ``llm_configurations.allowed_models`` list of the retirement's provider that
held one of the ids it replaces. Saved selections (``tenant_config.llm_enabled_models``,
``llm_configurations.allowed_models``, and ``guardrails.allowed_models`` and ``agent_guardrails.allowed_models`` in
schemas before ``0358_guardrail_catalog_columns``) then drop the retired ids.

History is left as recorded: usage events and summaries, execution metrics, evaluation runs and attempts, Agent Lab
message responses, Lab evaluation judge settings and recommendation proposals, and conversation parts keep the model
id they ran on.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
from typing import Any

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

BATCH_SIZE = 500
_SAMPLING_KEYS = ("temperature", "top_p", "frequency_penalty", "presence_penalty")
_LAB_SESSION_CONDITION = "extra_metadata ? 'agent_lab' AND (extra_metadata->'agent_lab')::text LIKE ANY(:patterns)"


@dataclass(frozen=True)
class ModelRetirement:
    """One retirement: each retired id's replacement and what each replacement accepts.

    ``accepted_reasoning_modes`` lists the reasoning modes besides ``effort`` each replacement accepts, and
    ``supported_efforts`` the efforts it accepts. ``provider`` is the ``llm_configurations.provider`` whose allowlists
    gain the replacements.
    """

    replacements: Mapping[str, str]
    accepted_reasoning_modes: Mapping[str, tuple[str, ...]]
    supported_efforts: Mapping[str, tuple[str, ...]]
    provider: str

    @property
    def retired_ids(self) -> list[str]:
        return list(self.replacements)

    def retired_for(self, replacement: str) -> list[str]:
        return [retired for retired, target in self.replacements.items() if target == replacement]

    def moved_runtime(self, values: dict[str, Any]) -> dict[str, Any] | None:
        """``values`` moved to its retired ``model``'s replacement without unaccepted settings; ``None`` if not
        retired."""
        model = values.get("model")
        replacement = self.replacements.get(model) if isinstance(model, str) else None
        if replacement is None:
            return None
        moved = {key: value for key, value in values.items() if key not in _SAMPLING_KEYS}
        reasoning = moved.get("reasoning")
        if isinstance(reasoning, dict) and not self._reasoning_accepted(reasoning, replacement):
            del moved["reasoning"]
        moved["model"] = replacement
        return moved

    def _reasoning_accepted(self, reasoning: dict[str, Any], replacement: str) -> bool:
        mode = reasoning.get("mode")
        if mode == "effort":
            return reasoning.get("effort") in self.supported_efforts[replacement]
        return mode in self.accepted_reasoning_modes[replacement]


def set_enabled_models_default(model_ids: tuple[str, ...]) -> None:
    op.alter_column(
        "tenant_config",
        "llm_enabled_models",
        existing_type=postgresql.JSONB(),
        server_default=sa.text(f"'{json.dumps(model_ids)}'::jsonb"),
    )


def retire_models(retirement: ModelRetirement) -> None:
    """Move every saved choice off ``retirement``'s retired ids, then drop them from saved selections."""
    bind = op.get_bind()
    retired = retirement.retired_ids
    moved = _move_documents(
        bind,
        table="agents",
        column="llm_config",
        column_type="json",
        condition="llm_config->>'model' = ANY(:retired)",
        params={"retired": retired},
        move=lambda document: _move_agent_llm_config(retirement, document),
        touch=True,
    )
    moved |= _move_documents(
        bind,
        table="conversations",
        column="extra_metadata",
        column_type="jsonb",
        condition=_LAB_SESSION_CONDITION,
        params={"patterns": [f'%"{model_id}"%' for model_id in retired]},
        move=lambda document: _move_lab_session(retirement, document),
        touch=False,
    )
    # The reflection model columns exist only in schemas before 0381_drop_reflection.
    present = {
        (table, column["name"])
        for table in ("agents", "tenant_config", "guardrails", "agent_guardrails")
        for column in sa.inspect(bind).get_columns(table)
    }
    if ("agents", "reflection_model") in present:
        moved |= _move_model_column(bind, retirement, "agents", "reflection_model")
    moved |= _move_model_column(bind, retirement, "tenant_config", "default_model")
    if ("tenant_config", "default_reflection_model") in present:
        moved |= _move_model_column(bind, retirement, "tenant_config", "default_reflection_model")
    moved |= _move_object_values(bind, retirement, table="tenant_config", column="llm_helper_models", path=())
    moved |= _move_model_column(bind, retirement, "guardrails", "model")
    moved |= _move_model_column(bind, retirement, "agent_guardrails", "model")
    moved |= _move_object_values(bind, retirement, table="tools", column="configuration", path=("locked_arguments",))
    _enable_replacements(bind, retirement, moved)
    # The guardrail allowlists exist only in schemas before 0358_guardrail_catalog_columns, so a retirement
    # revision on either side of it drops retired ids from every selection its schema has.
    for table, column in (
        ("tenant_config", "llm_enabled_models"),
        ("llm_configurations", "allowed_models"),
        ("guardrails", "allowed_models"),
        ("agent_guardrails", "allowed_models"),
    ):
        if table in {"guardrails", "agent_guardrails"} and (table, column) not in present:
            continue
        _remove_from_selection(bind, retirement, table, column)


def _move_member(retirement: ModelRetirement, container: Any, key: str) -> str | None:
    """Move ``container[key]`` in place; return the replacement it moved to."""
    if not isinstance(container, dict) or not isinstance(container.get(key), dict):
        return None
    moved = retirement.moved_runtime(container[key])
    if moved is None:
        return None
    container[key] = moved
    return moved["model"]


def _move_lab_session(retirement: ModelRetirement, document: Any) -> set[str]:
    """Move the dispatchable runtime objects of one Lab session in place; return the replacements used."""
    lab = document.get("agent_lab") if isinstance(document, dict) else None
    if not isinstance(lab, dict):
        return set()
    replacements: set[str | None] = set()
    candidates = lab.get("candidates")
    for candidate in candidates if isinstance(candidates, list) else ():
        replacements.add(_move_member(retirement, candidate, "runtime_defaults"))
        replacements.add(_move_member(retirement, candidate, "runtime_overrides"))
    replacements.add(_move_member(retirement, lab.get("source_seed"), "source_runtime_defaults"))
    replacements.add(_move_member(retirement, lab.get("evaluation_source"), "runtime_overrides"))
    return {replacement for replacement in replacements if replacement is not None}


def _move_agent_llm_config(retirement: ModelRetirement, document: Any) -> set[str]:
    moved = retirement.moved_runtime(document) if isinstance(document, dict) else None
    if moved is None:
        return set()
    document.clear()
    document.update(moved)
    return {moved["model"]}


def _move_documents(
    bind: sa.Connection,
    *,
    table: str,
    column: str,
    column_type: str,
    condition: str,
    params: dict[str, Any],
    move: Callable[[Any], set[str]],
    touch: bool,
) -> set[str]:
    select = sa.text(
        f"""
        SELECT id, {column}::text AS value
        FROM {table}
        WHERE id > :after AND ({condition})
        ORDER BY id
        LIMIT :limit
        FOR UPDATE
        """
    )
    touched = ", updated_at = now()" if touch else ""
    update = sa.text(f"UPDATE {table} SET {column} = CAST(:value AS {column_type}){touched} WHERE id = :id")
    replacements: set[str] = set()
    after = ""
    while True:
        rows = bind.execute(select, {**params, "after": after, "limit": BATCH_SIZE}).all()
        if not rows:
            return replacements
        updates = []
        for row in rows:
            document = json.loads(row.value)
            used = move(document)
            if used:
                replacements |= used
                updates.append({"id": row.id, "value": json.dumps(document, ensure_ascii=False)})
        if updates:
            bind.execute(update, updates)
        after = rows[-1].id


def _move_model_column(bind: sa.Connection, retirement: ModelRetirement, table: str, column: str) -> set[str]:
    replacements: set[str] = set()
    for retired, replacement in retirement.replacements.items():
        result = bind.execute(
            sa.text(f"UPDATE {table} SET {column} = :replacement, updated_at = now() WHERE {column} = :retired"),
            {"replacement": replacement, "retired": retired},
        )
        if result.rowcount:
            replacements.add(replacement)
    return replacements


def _move_object_values(
    bind: sa.Connection, retirement: ModelRetirement, *, table: str, column: str, path: tuple[str, ...]
) -> set[str]:
    """Replace each retired id among the values of the JSONB object at ``path`` in ``table.column``."""
    target = f"{column} #> CAST(:path AS text[])"
    moved_object = f"""(
        SELECT jsonb_object_agg(
            entry.key,
            CASE WHEN entry.value = to_jsonb(CAST(:retired AS text))
                 THEN to_jsonb(CAST(:replacement AS text))
                 ELSE entry.value
            END
        )
        FROM jsonb_each({target}) AS entry
    )"""
    # ``jsonb_set`` leaves its target unchanged for an empty path, so a top-level object is replaced whole.
    moved_column = f"jsonb_set({column}, CAST(:path AS text[]), {moved_object})" if path else moved_object
    replacements: set[str] = set()
    for retired, replacement in retirement.replacements.items():
        result = bind.execute(
            sa.text(
                f"""
                UPDATE {table}
                SET {column} = {moved_column},
                    updated_at = now()
                WHERE jsonb_typeof({target}) = 'object'
                  AND jsonb_path_exists(
                      {target}, '$.* ? (@ == $retired)', jsonb_build_object('retired', CAST(:retired AS text))
                  )
                """
            ),
            {"replacement": replacement, "retired": retired, "path": list(path)},
        )
        if result.rowcount:
            replacements.add(replacement)
    return replacements


def _enable_replacements(bind: sa.Connection, retirement: ModelRetirement, moved: set[str]) -> None:
    for replacement in dict.fromkeys(retirement.replacements.values()):
        params = {
            "replacement": replacement,
            "retired": retirement.retired_for(replacement),
            "moved": replacement in moved,
            "provider": retirement.provider,
        }
        bind.execute(
            sa.text(
                """
                UPDATE tenant_config
                SET llm_enabled_models = llm_enabled_models || to_jsonb(CAST(:replacement AS text)),
                    updated_at = now()
                WHERE NOT llm_enabled_models ? :replacement
                  AND (llm_enabled_models ?| CAST(:retired AS text[]) OR :moved)
                """
            ),
            params,
        )
        bind.execute(
            sa.text(
                """
                UPDATE llm_configurations
                SET allowed_models = allowed_models || to_jsonb(CAST(:replacement AS text)),
                    updated_at = now()
                WHERE provider = :provider
                  AND deleted_at IS NULL
                  AND NOT allowed_models ? :replacement
                  AND allowed_models ?| CAST(:retired AS text[])
                """
            ),
            params,
        )


def _remove_from_selection(bind: sa.Connection, retirement: ModelRetirement, table: str, column: str) -> None:
    bind.execute(
        sa.text(
            f"""
            UPDATE {table}
            SET {column} = {column} - CAST(:retired AS text[]),
                updated_at = now()
            WHERE {column} ?| CAST(:retired AS text[])
            """
        ),
        {"retired": retirement.retired_ids},
    )
