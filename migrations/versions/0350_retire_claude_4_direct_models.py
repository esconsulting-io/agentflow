"""Move saved model choices off the retired direct-Anthropic Claude Opus 4, Opus 4.1 and Sonnet 4 routes.

Anthropic retired ``claude-opus-4-20250514`` and ``claude-sonnet-4-20250514`` on 2026-06-15 and
``claude-opus-4-1-20250805`` on 2026-08-05 (https://platform.claude.com/docs/en/about-claude/model-deprecations), and
the code catalog no longer carries ``anthropic/claude-opus-4-20250522``, ``anthropic/claude-opus-4-1-20250805`` or
``anthropic/claude-sonnet-4-20250514``. Agent hydration rejects a ``llm_config.model`` or ``reflection_model`` that is
not a catalog id, so every saved choice that a run dispatches is moved to Anthropic's published replacement:

- Claude Opus 4 and Opus 4.1 -> ``anthropic/claude-opus-4-8``;
- Claude Sonnet 4 -> ``anthropic/claude-sonnet-5-5``.

Choices moved:

- ``agents.llm_config.model`` and ``agents.reflection_model`` (agents and sub-agents);
- ``tenant_config.default_model``, ``tenant_config.default_reflection_model`` and every
  ``tenant_config.llm_helper_models`` value;
- ``guardrails.model`` and ``agent_guardrails.model``;
- in Agent Lab sessions (``conversations.extra_metadata.agent_lab``): each ``candidates[*].runtime_defaults`` and
  ``candidates[*].runtime_overrides``, ``source_seed.source_runtime_defaults`` and
  ``evaluation_source.runtime_overrides``.

A moved ``llm_config`` or Lab runtime object drops the settings its replacement does not accept: every sampling
parameter (neither replacement takes ``temperature``, ``top_p``, ``frequency_penalty`` or ``presence_penalty``), a
reasoning token budget (neither replacement takes one), and for Sonnet 5.5, whose reasoning is mandatory, a disabled
reasoning choice or an effort outside its supported efforts. A dropped reasoning choice leaves the run on its model's
default effort.

Each replacement is added to ``tenant_config.llm_enabled_models`` when that list held one of the ids it replaces or a
choice moved to it, and to a non-deleted Anthropic ``llm_configurations.allowed_models`` list that held one of the
ids it replaces. Saved selections (``tenant_config.llm_enabled_models``, ``llm_configurations.allowed_models``,
``guardrails.allowed_models`` and ``agent_guardrails.allowed_models``) then drop the retired ids, and the
``llm_enabled_models`` column default drops them.

History is left as recorded: usage events and summaries, execution metrics, evaluation runs and attempts, Agent Lab
message responses, Lab evaluation judge settings and recommendation proposals, and conversation parts keep the model
id they ran on.

``backward_compatible = True``: every value written here is a catalog id of the previous release.

Revision ID: 0350_retire_claude_4_direct_models
Revises: 0349_tenant_web_search_provider
Create Date: 2026-11-17
"""

from __future__ import annotations

from collections.abc import Callable
import json
from typing import Any

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0350_retire_claude_4_direct_models"
down_revision = "0349_tenant_web_search_provider"
branch_labels = None
depends_on = None
backward_compatible = True

BATCH_SIZE = 500
_OPUS_REPLACEMENT = "anthropic/claude-opus-4-8"
_SONNET_REPLACEMENT = "anthropic/claude-sonnet-5-5"
REPLACEMENTS = {
    "anthropic/claude-opus-4-20250522": _OPUS_REPLACEMENT,
    "anthropic/claude-opus-4-1-20250805": _OPUS_REPLACEMENT,
    "anthropic/claude-sonnet-4-20250514": _SONNET_REPLACEMENT,
}
RETIRED_MODEL_IDS = tuple(REPLACEMENTS)
_SAMPLING_KEYS = ("temperature", "top_p", "frequency_penalty", "presence_penalty")
# Reasoning modes each replacement accepts besides ``effort``, and the efforts it accepts.
_ACCEPTED_REASONING_MODES = {
    _OPUS_REPLACEMENT: ("omitted", "enabled", "disabled"),
    _SONNET_REPLACEMENT: ("omitted", "enabled"),
}
_SUPPORTED_EFFORTS = {
    _OPUS_REPLACEMENT: ("low", "medium", "high", "xhigh", "max"),
    _SONNET_REPLACEMENT: ("low", "medium", "high", "xhigh", "max"),
}
_LAB_SESSION_CONDITION = "extra_metadata ? 'agent_lab' AND (extra_metadata->'agent_lab')::text LIKE ANY(:patterns)"

_PREVIOUS_ENABLED_MODELS_DEFAULT = (
    "openai/gpt-5.5",
    "openai/gpt-5.5-pro",
    "openai/gpt-5.4",
    "openai/gpt-5.4-mini",
    "openai/gpt-5.4-nano",
    "anthropic/claude-sonnet-4-20250514",
    "anthropic/claude-opus-4-20250522",
    "anthropic/claude-opus-4-1-20250805",
    "anthropic/claude-opus-4-5-20251101",
    "anthropic/claude-opus-4-6",
    "anthropic/claude-sonnet-4-6",
    "anthropic/claude-opus-4-7",
    "anthropic/claude-opus-4-8",
    "anthropic/claude-sonnet-4-5-20250929",
    "anthropic/claude-haiku-4-5-20251001",
    "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
    "bedrock/anthropic.claude-3-7-sonnet-20250219-v1:0",
    "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0",
    "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
    "xai/grok-3",
    "xai/grok-3-mini",
    "xai/grok-4",
    "xai/grok-4.3",
    "xai/grok-4.20",
    "xai/grok-4.20-0309-reasoning",
    "xai/grok-4.20-non-reasoning",
    "xai/grok-4.20-0309-non-reasoning",
    "xai/grok-4.20-multi-agent",
    "xai/grok-4.20-multi-agent-0309",
    "xai/grok-4-1-fast-reasoning",
    "xai/grok-4-1-fast-non-reasoning",
    "gemini/gemini-3.1-pro-preview",
    "gemini/gemini-3-flash-preview",
    "gemini/gemini-3.5-flash",
    "gemini/gemini-3.1-flash-lite",
    "gemini/gemini-2.5-pro",
    "gemini/gemini-2.5-flash",
    "gemini/gemini-2.5-flash-lite",
    "openrouter/cohere/north-mini-code:free",
    "openrouter/deepseek/deepseek-v4-flash",
    "openrouter/deepseek/deepseek-v4-pro",
    "openrouter/google/gemma-3-27b-it",
    "openrouter/meta-llama/llama-3.3-70b-instruct",
    "openrouter/meta/muse-spark-1.1",
    "openrouter/minimax/minimax-m3",
    "openrouter/mistralai/codestral-2508",
    "openrouter/mistralai/mistral-large-2512",
    "openrouter/moonshotai/kimi-k3",
    "openrouter/openai/gpt-oss-safeguard-20b",
    "openrouter/poolside/laguna-s-2.1",
    "openrouter/qwen/qwen3-235b-a22b-thinking-2507",
    "openrouter/qwen/qwen3.7-max",
    "openrouter/thinkingmachines/inkling",
    "openrouter/z-ai/glm-5.2",
)
_ENABLED_MODELS_DEFAULT = tuple(
    model_id for model_id in _PREVIOUS_ENABLED_MODELS_DEFAULT if model_id not in REPLACEMENTS
)


def _set_enabled_models_default(model_ids: tuple[str, ...]) -> None:
    op.alter_column(
        "tenant_config",
        "llm_enabled_models",
        existing_type=postgresql.JSONB(),
        server_default=sa.text(f"'{json.dumps(model_ids)}'::jsonb"),
    )


def _retired_for(replacement: str) -> list[str]:
    return [retired for retired, target in REPLACEMENTS.items() if target == replacement]


def _reasoning_accepted(reasoning: dict[str, Any], replacement: str) -> bool:
    mode = reasoning.get("mode")
    if mode == "effort":
        return reasoning.get("effort") in _SUPPORTED_EFFORTS[replacement]
    return mode in _ACCEPTED_REASONING_MODES[replacement]


def moved_runtime(values: dict[str, Any]) -> dict[str, Any] | None:
    """``values`` moved to its retired ``model``'s replacement without unaccepted settings; ``None`` if not retired."""
    model = values.get("model")
    replacement = REPLACEMENTS.get(model) if isinstance(model, str) else None
    if replacement is None:
        return None
    moved = {key: value for key, value in values.items() if key not in _SAMPLING_KEYS}
    reasoning = moved.get("reasoning")
    if isinstance(reasoning, dict) and not _reasoning_accepted(reasoning, replacement):
        del moved["reasoning"]
    moved["model"] = replacement
    return moved


def _move_member(container: Any, key: str) -> str | None:
    """Move ``container[key]`` in place; return the replacement it moved to."""
    if not isinstance(container, dict) or not isinstance(container.get(key), dict):
        return None
    moved = moved_runtime(container[key])
    if moved is None:
        return None
    container[key] = moved
    return moved["model"]


def move_lab_session(document: Any) -> set[str]:
    """Move the dispatchable runtime objects of one Lab session in place; return the replacements used."""
    lab = document.get("agent_lab") if isinstance(document, dict) else None
    if not isinstance(lab, dict):
        return set()
    replacements: set[str | None] = set()
    candidates = lab.get("candidates")
    for candidate in candidates if isinstance(candidates, list) else ():
        replacements.add(_move_member(candidate, "runtime_defaults"))
        replacements.add(_move_member(candidate, "runtime_overrides"))
    replacements.add(_move_member(lab.get("source_seed"), "source_runtime_defaults"))
    replacements.add(_move_member(lab.get("evaluation_source"), "runtime_overrides"))
    return {replacement for replacement in replacements if replacement is not None}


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


def _move_agent_llm_config(document: Any) -> set[str]:
    moved = moved_runtime(document) if isinstance(document, dict) else None
    if moved is None:
        return set()
    document.clear()
    document.update(moved)
    return {moved["model"]}


def _move_model_column(bind: sa.Connection, table: str, column: str) -> set[str]:
    replacements: set[str] = set()
    for retired, replacement in REPLACEMENTS.items():
        result = bind.execute(
            sa.text(f"UPDATE {table} SET {column} = :replacement, updated_at = now() WHERE {column} = :retired"),
            {"replacement": replacement, "retired": retired},
        )
        if result.rowcount:
            replacements.add(replacement)
    return replacements


def _move_helper_models(bind: sa.Connection) -> set[str]:
    replacements: set[str] = set()
    for retired, replacement in REPLACEMENTS.items():
        result = bind.execute(
            sa.text(
                """
                UPDATE tenant_config
                SET llm_helper_models = (
                        SELECT jsonb_object_agg(
                            helper.key,
                            CASE WHEN helper.value = to_jsonb(CAST(:retired AS text))
                                 THEN to_jsonb(CAST(:replacement AS text))
                                 ELSE helper.value
                            END
                        )
                        FROM jsonb_each(llm_helper_models) AS helper
                    ),
                    updated_at = now()
                WHERE EXISTS (
                    SELECT 1 FROM jsonb_each_text(llm_helper_models) AS helper WHERE helper.value = :retired
                )
                """
            ),
            {"replacement": replacement, "retired": retired},
        )
        if result.rowcount:
            replacements.add(replacement)
    return replacements


def _enable_replacements(bind: sa.Connection, moved: set[str]) -> None:
    for replacement in dict.fromkeys(REPLACEMENTS.values()):
        params = {"replacement": replacement, "retired": _retired_for(replacement), "moved": replacement in moved}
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
                WHERE provider = 'anthropic'
                  AND deleted_at IS NULL
                  AND NOT allowed_models ? :replacement
                  AND allowed_models ?| CAST(:retired AS text[])
                """
            ),
            params,
        )


def _remove_from_selection(bind: sa.Connection, table: str, column: str) -> None:
    bind.execute(
        sa.text(
            f"""
            UPDATE {table}
            SET {column} = {column} - CAST(:retired AS text[]),
                updated_at = now()
            WHERE {column} ?| CAST(:retired AS text[])
            """
        ),
        {"retired": list(RETIRED_MODEL_IDS)},
    )


def upgrade() -> None:
    bind = op.get_bind()
    moved = _move_documents(
        bind,
        table="agents",
        column="llm_config",
        column_type="json",
        condition="llm_config->>'model' = ANY(:retired)",
        params={"retired": list(RETIRED_MODEL_IDS)},
        move=_move_agent_llm_config,
        touch=True,
    )
    moved |= _move_documents(
        bind,
        table="conversations",
        column="extra_metadata",
        column_type="jsonb",
        condition=_LAB_SESSION_CONDITION,
        params={"patterns": [f'%"{model_id}"%' for model_id in RETIRED_MODEL_IDS]},
        move=move_lab_session,
        touch=False,
    )
    moved |= _move_model_column(bind, "agents", "reflection_model")
    moved |= _move_model_column(bind, "tenant_config", "default_model")
    moved |= _move_model_column(bind, "tenant_config", "default_reflection_model")
    moved |= _move_helper_models(bind)
    moved |= _move_model_column(bind, "guardrails", "model")
    moved |= _move_model_column(bind, "agent_guardrails", "model")
    _enable_replacements(bind, moved)
    _remove_from_selection(bind, "tenant_config", "llm_enabled_models")
    _remove_from_selection(bind, "llm_configurations", "allowed_models")
    _remove_from_selection(bind, "guardrails", "allowed_models")
    _remove_from_selection(bind, "agent_guardrails", "allowed_models")
    _set_enabled_models_default(_ENABLED_MODELS_DEFAULT)


def downgrade() -> None:
    # Moved choices and removed selections are not restored: the retired routes cannot be dispatched.
    _set_enabled_models_default(_PREVIOUS_ENABLED_MODELS_DEFAULT)
