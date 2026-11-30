"""Registration of code-declared guardrails."""

import threading

from framework.guardrails.config import validate_guardrail_config
from framework.guardrails.definition import GuardrailDefinition
from framework.guardrails.validation import (
    validate_guardrail_check_every_n_messages,
    validate_guardrail_on_violation,
    validate_guardrail_on_violation_for_stage,
)
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class GuardrailRegistry:
    """Global registry of code-declared guardrail definitions.

    ``framework.guardrails.definitions`` registers the built-ins here, mirroring
    ``system_kb`` registration for pure-config resources. Definitions are
    process-wide and identical across tenants; tenant bootstrap upserts them
    into the per-tenant ``guardrails`` catalog.

    Registration is idempotent for a re-import of the same slug (a frozen
    definition compares equal to itself) and fails loudly when the same slug is
    registered with different configuration. Insertion order is preserved so
    downstream consumers see a stable, code-declared order.
    """

    def __init__(self) -> None:
        self._definitions: dict[str, GuardrailDefinition] = {}
        self._lock = threading.RLock()

    def register(self, definition: GuardrailDefinition) -> GuardrailDefinition:
        validate_guardrail_config(definition, definition.default_config)
        validate_guardrail_check_every_n_messages(definition.default_check_every_n_messages)
        validate_guardrail_on_violation_for_stage(
            validate_guardrail_on_violation(definition.default_on_violation), definition.stage
        )
        with self._lock:
            existing = self._definitions.get(definition.slug)
            if existing is not None and existing != definition:
                raise ValueError(
                    f"Conflicting guardrail registration for slug {definition.slug!r}: "
                    f"already registered with different configuration."
                )
            self._definitions[definition.slug] = definition
            logger.debug(f"Registered guardrail definition {definition.slug!r}")
            return definition

    def get(self, slug: str) -> GuardrailDefinition | None:
        with self._lock:
            return self._definitions.get(slug)

    def list_definitions(self) -> list[GuardrailDefinition]:
        with self._lock:
            return list(self._definitions.values())

    def slugs(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._definitions)

    def clear(self) -> None:
        """Clear all registered guardrails (test-only)."""
        with self._lock:
            self._definitions.clear()


# Global instance
guardrail_registry = GuardrailRegistry()
