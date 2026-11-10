"""Code-declared guardrail definition + deterministic catalog id.

A :class:`GuardrailDefinition` is the code-owned source of truth for one
guardrail, held in ``framework.registry.guardrail_registry``. It is the
guardrail analog of an ``ArtifactDefault`` (see
``framework.artifacts.defaults``): the registry formalizes the definition,
tenant bootstrap upserts it into the per-tenant ``guardrails`` catalog table,
and the ``agent_guardrails`` junction records the default agent bindings.

This module is a leaf (stdlib only) so the low-level ``framework.registry`` can
import it without a cycle.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal
import uuid

GuardrailCadence = Literal["every_turn", "first_message"]
GuardrailStage = Literal["prompt", "response"]
GuardrailExecutionMode = Literal["blocking", "background"]
GuardrailEvaluatorType = Literal["llm", "deterministic"]
DeterministicGuardrailEvaluator = Callable[[str, Mapping[str, object]], tuple[str, ...]]
GUARDRAIL_CADENCES: frozenset[str] = frozenset({"every_turn", "first_message"})
GUARDRAIL_STAGES: frozenset[str] = frozenset({"prompt", "response"})
GUARDRAIL_EXECUTION_MODES: frozenset[str] = frozenset({"blocking", "background"})
GUARDRAIL_EVALUATOR_TYPES: frozenset[str] = frozenset({"llm", "deterministic"})
_CONFIG_SCHEMA_KEYS = frozenset({"type", "properties", "required", "additionalProperties"})
_CONFIG_FIELD_SCHEMA_KEYS = frozenset({"type", "title", "description", "minimum"})
_CONFIG_FIELD_TYPES = frozenset({"integer", "string"})

# Stable namespace so the same guardrail slug always maps to the same catalog
# UUID across processes and tenants (mirrors ``artifact_id_for``). The migration
# backfill and bootstrap upsert both key on this, so the rows they write
# converge on one identity.
_GUARDRAIL_ID_NAMESPACE = uuid.UUID("a3f5e1b2-0000-0000-0000-000000000003")


def guardrail_id_for(slug: str) -> str:
    """Deterministic UUID for a framework-shipped guardrail, keyed on its slug."""
    return str(uuid.uuid5(_GUARDRAIL_ID_NAMESPACE, slug))


def _empty_config_schema() -> dict[str, object]:
    return {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }


def validate_guardrail_evaluator_settings(
    slug: str,
    *,
    evaluator_type: GuardrailEvaluatorType,
    policy: str | None,
    model: str | None,
    deterministic_evaluator: DeterministicGuardrailEvaluator | None,
    model_required: bool,
) -> None:
    """Require LLM guardrails to carry a policy (and, when ``model_required``, a model).

    A definition may leave its model unset; the tenant model waterfall picks it at
    catalog convergence. A runtime guardrail always carries one. Deterministic
    guardrails require an evaluator and neither policy nor model.
    """
    if evaluator_type == "llm":
        if not policy:
            raise ValueError(f"LLM guardrail {slug!r} requires a policy")
        if model_required and not model:
            raise ValueError(f"LLM guardrail {slug!r} requires a model")
        if deterministic_evaluator is not None:
            raise ValueError(f"LLM guardrail {slug!r} cannot declare a deterministic evaluator")
        return
    if policy is not None or model is not None:
        raise ValueError(f"Deterministic guardrail {slug!r} cannot declare LLM settings")
    if deterministic_evaluator is None:
        raise ValueError(f"Deterministic guardrail {slug!r} requires an evaluator")


def _validate_config_schema(slug: str, schema: dict[str, object]) -> None:
    """Require the flat field contract rendered by the guardrail settings UI."""
    if set(schema) != _CONFIG_SCHEMA_KEYS:
        raise ValueError(f"GuardrailDefinition {slug!r} config_schema has unsupported keys")
    properties = schema.get("properties")
    required = schema.get("required")
    if (
        schema.get("type") != "object"
        or schema.get("additionalProperties") is not False
        or not isinstance(properties, dict)
        or not isinstance(required, list)
        or any(not isinstance(key, str) for key in required)
        or len(required) != len(set(required))
        or any(key not in properties for key in required)
    ):
        raise ValueError(f"GuardrailDefinition {slug!r} config_schema must describe one closed flat object")
    for key, field_schema in properties.items():
        if not isinstance(key, str) or not key or not isinstance(field_schema, dict):
            raise ValueError(f"GuardrailDefinition {slug!r} config_schema has an invalid field")
        if not set(field_schema).issubset(_CONFIG_FIELD_SCHEMA_KEYS):
            raise ValueError(f"GuardrailDefinition {slug!r} config field {key!r} has unsupported keys")
        field_type = field_schema.get("type")
        if field_type not in _CONFIG_FIELD_TYPES:
            raise ValueError(f"GuardrailDefinition {slug!r} config field {key!r} has unsupported type")
        if "minimum" in field_schema and (
            field_type != "integer"
            or isinstance(field_schema["minimum"], bool)
            or not isinstance(field_schema["minimum"], int | float)
        ):
            raise ValueError(f"GuardrailDefinition {slug!r} config field {key!r} has invalid minimum")
        title = field_schema.get("title")
        if not isinstance(title, str) or not title:
            raise ValueError(f"GuardrailDefinition {slug!r} config field {key!r} requires a title")
        if "description" in field_schema and not isinstance(field_schema["description"], str):
            raise ValueError(f"GuardrailDefinition {slug!r} config field {key!r} has invalid description")


@dataclass(frozen=True, slots=True)
class GuardrailDefinition:
    """One code-declared guardrail and its shipped defaults.

    Tenant bootstrap seeds each built-in whose ``assigned_by_default`` is true
    into an agent-owned ``agent_guardrails`` snapshot for every active agent.
    Catalog availability controls new assignment; the instance's active flag
    controls runtime participation.
    """

    slug: str
    label: str
    description: str
    stage: GuardrailStage
    execution_mode: GuardrailExecutionMode
    evaluator_type: GuardrailEvaluatorType
    default_replacement_message: str
    cadence: GuardrailCadence
    assigned_by_default: bool
    mandatory: bool = False
    default_policy: str | None = None
    default_model: str | None = None
    default_config: dict[str, object] = field(default_factory=dict)
    config_schema: dict[str, object] = field(default_factory=_empty_config_schema)
    deterministic_evaluator: DeterministicGuardrailEvaluator | None = None
    user_prompt_only: bool = False

    def __post_init__(self) -> None:
        if not self.slug or not self.slug.strip():
            raise ValueError("GuardrailDefinition.slug must be a non-empty string")
        if self.cadence not in GUARDRAIL_CADENCES:
            raise ValueError(
                f"GuardrailDefinition {self.slug!r} cadence must be one of "
                f"{sorted(GUARDRAIL_CADENCES)}; got {self.cadence!r}"
            )
        if self.stage not in GUARDRAIL_STAGES:
            raise ValueError(f"GuardrailDefinition {self.slug!r} has invalid stage {self.stage!r}")
        if self.execution_mode not in GUARDRAIL_EXECUTION_MODES:
            raise ValueError(f"GuardrailDefinition {self.slug!r} has invalid execution_mode {self.execution_mode!r}")
        if self.evaluator_type not in GUARDRAIL_EVALUATOR_TYPES:
            raise ValueError(f"GuardrailDefinition {self.slug!r} has invalid evaluator_type {self.evaluator_type!r}")
        validate_guardrail_evaluator_settings(
            self.slug,
            evaluator_type=self.evaluator_type,
            policy=self.default_policy,
            model=self.default_model,
            deterministic_evaluator=self.deterministic_evaluator,
            model_required=False,
        )
        _validate_config_schema(self.slug, self.config_schema)

    @property
    def id(self) -> str:
        return guardrail_id_for(self.slug)
