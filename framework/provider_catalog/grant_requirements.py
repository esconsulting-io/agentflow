"""Declared shared capabilities included in a request's batched grant lookup."""

from dataclasses import dataclass
import threading


@dataclass(frozen=True, slots=True)
class SharedIntegrationGrantRequirement:
    provider_id: str
    capabilities: tuple[str, ...]


_REQUIREMENTS_LOCK = threading.Lock()
# allow[ASYNC-3/module-global-state:import-time-registry]: filled by extension registration at startup
_DECLARED_REQUIREMENTS: dict[str, tuple[str, ...]] = {}


def register_shared_integration_requirement(requirement: SharedIntegrationGrantRequirement) -> None:
    """Declare host capabilities that grant lookups resolve together; repeated declarations merge."""
    validated = _validate_requirement(requirement)
    with _REQUIREMENTS_LOCK:
        existing = _DECLARED_REQUIREMENTS.get(validated.provider_id, ())
        _DECLARED_REQUIREMENTS[validated.provider_id] = tuple(dict.fromkeys((*existing, *validated.capabilities)))


def declared_shared_integration_requirements() -> tuple[SharedIntegrationGrantRequirement, ...]:
    """Every declared requirement in a stable provider order."""
    with _REQUIREMENTS_LOCK:
        return tuple(
            SharedIntegrationGrantRequirement(provider_id=provider_id, capabilities=capabilities)
            for provider_id, capabilities in sorted(_DECLARED_REQUIREMENTS.items())
        )


def restore_declared_shared_integration_requirements(
    requirements: tuple[SharedIntegrationGrantRequirement, ...],
) -> None:
    """Replace every declared requirement with ``requirements`` (a ``declared_shared_integration_requirements()``)."""
    validated = [_validate_requirement(requirement) for requirement in requirements]
    with _REQUIREMENTS_LOCK:
        _DECLARED_REQUIREMENTS.clear()
        for requirement in validated:
            existing = _DECLARED_REQUIREMENTS.get(requirement.provider_id, ())
            _DECLARED_REQUIREMENTS[requirement.provider_id] = tuple(
                dict.fromkeys((*existing, *requirement.capabilities))
            )


def _validate_requirement(requirement: SharedIntegrationGrantRequirement) -> SharedIntegrationGrantRequirement:
    if not isinstance(requirement.provider_id, str) or not requirement.provider_id.strip():
        raise ValueError("shared integration grant provider_id must be a non-empty string")
    if requirement.provider_id != requirement.provider_id.strip():
        raise ValueError("shared integration grant provider_id must not contain surrounding whitespace")

    capabilities = tuple(requirement.capabilities)
    if not capabilities:
        raise ValueError("shared integration grant capabilities must not be empty")
    for capability in capabilities:
        if not isinstance(capability, str) or not capability.strip():
            raise ValueError("shared integration grant capability must be a non-empty string")
        if capability != capability.strip():
            raise ValueError("shared integration grant capability must not contain surrounding whitespace")

    return SharedIntegrationGrantRequirement(provider_id=requirement.provider_id, capabilities=capabilities)
