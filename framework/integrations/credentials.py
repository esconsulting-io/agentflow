"""Credential resolution primitives for first-party integrations."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class CredentialKind(StrEnum):
    """Supported credential families for integration resolution."""

    API_KEY = "api_key"


class CredentialSource(StrEnum):
    """Where a credential resolved from, without exposing the credential value."""

    TENANT = "tenant"
    PLATFORM = "platform"
    MISSING = "missing"


class CredentialFallbackPolicy(StrEnum):
    """Ordered fallback policy used by a resolver."""

    TENANT_THEN_PLATFORM = "tenant_then_platform"


@dataclass(frozen=True)
class ResolvedCredential:
    """Resolved credential plus non-secret source metadata.

    ``secret_value`` is deliberately excluded from dataclass repr/comparison so
    accidental logging or test failures do not print credential material. Use
    ``public_metadata`` for API/log-safe source reporting.
    """

    kind: CredentialKind
    provider_id: str
    source: CredentialSource
    fallback_policy: CredentialFallbackPolicy
    integration_id: str | None = None
    field_id: str | None = None
    platform_env_var: str | None = None
    secret_value: str | None = field(default=None, repr=False, compare=False)

    @property
    def configured(self) -> bool:
        return self.source in {CredentialSource.TENANT, CredentialSource.PLATFORM}

    def public_metadata(self) -> dict[str, str | bool | None]:
        """Return source metadata safe to surface outside the secret boundary."""

        return {
            "kind": self.kind.value,
            "provider_id": self.provider_id,
            "integration_id": self.integration_id,
            "field_id": self.field_id,
            "source": self.source.value,
            "configured": self.configured,
            "fallback_policy": self.fallback_policy.value,
            "platform_env_var": self.platform_env_var,
        }
