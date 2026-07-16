"""Code-declared guardrail definition + deterministic catalog id.

A :class:`GuardrailDefinition` is the code-owned source of truth for one
guardrail, held in ``framework.registry.guardrail_registry``. It is the
guardrail analog of an ``ArtifactDefault`` (see
``framework.artifacts.defaults``): the registry formalizes the definition,
tenant bootstrap upserts it into the per-tenant ``guardrails`` catalog table,
and the ``agent_guardrails`` junction records the default agent bindings.

This module is intentionally a leaf (stdlib + guardrail constants only) so the
low-level ``framework.registry`` can import it without a cycle.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
import uuid

GuardrailCadence = Literal["every_turn", "first_message"]
_GUARDRAIL_CADENCES: frozenset[str] = frozenset({"every_turn", "first_message"})

# Stable namespace so the same guardrail slug always maps to the same catalog
# UUID across processes and tenants (mirrors ``artifact_id_for``). The migration
# backfill and bootstrap upsert both key on this, so the rows they write
# converge on one identity.
_GUARDRAIL_ID_NAMESPACE = uuid.UUID("a3f5e1b2-0000-0000-0000-000000000003")


def guardrail_id_for(slug: str) -> str:
    """Deterministic UUID for a framework-shipped guardrail, keyed on its slug."""
    return str(uuid.uuid5(_GUARDRAIL_ID_NAMESPACE, slug))


@dataclass(frozen=True, slots=True)
class GuardrailDefinition:
    """One code-declared guardrail and its shipped defaults.

    All built-ins bind to every agent: prompt guardrails run for a conversation
    regardless of which agent is its root, so tenant bootstrap seeds each
    definition into ``agent_guardrails`` for every active agent.
    """

    slug: str
    label: str
    description: str
    guardrail_type: str
    default_policy: str
    default_model: str
    allowed_models: tuple[str, ...]
    default_replacement_message: str
    cadence: GuardrailCadence
    default_enabled: bool

    def __post_init__(self) -> None:
        if not self.slug or not self.slug.strip():
            raise ValueError("GuardrailDefinition.slug must be a non-empty string")
        if self.cadence not in _GUARDRAIL_CADENCES:
            raise ValueError(
                f"GuardrailDefinition {self.slug!r} cadence must be one of "
                f"{sorted(_GUARDRAIL_CADENCES)}; got {self.cadence!r}"
            )
        if not self.allowed_models:
            raise ValueError(f"GuardrailDefinition {self.slug!r} requires at least one allowed model")
        if self.default_model not in self.allowed_models:
            raise ValueError(
                f"GuardrailDefinition {self.slug!r} default_model {self.default_model!r} must be in allowed_models"
            )

    @property
    def id(self) -> str:
        return guardrail_id_for(self.slug)
