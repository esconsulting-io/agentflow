"""Unified credential resolver for first-party integrations."""

from __future__ import annotations

from functools import cache

from framework.integrations.credentials import CredentialKind, ResolvedCredential
from framework.services.tenant_external_api_key_service import (
    TenantExternalApiKeyService,
    get_tenant_external_api_key_service,
)


class CredentialResolver:
    """Resolve integration credentials through provider-specific backing stores."""

    def __init__(self, external_api_key_service: TenantExternalApiKeyService | None = None) -> None:
        self._external_api_key_service = external_api_key_service

    @property
    def external_api_key_service(self) -> TenantExternalApiKeyService:
        if self._external_api_key_service is None:
            self._external_api_key_service = get_tenant_external_api_key_service()
        return self._external_api_key_service

    async def resolve(self, *, kind: CredentialKind, provider: str, tenant_id: str | None = None) -> ResolvedCredential:
        """Resolve one credential by kind and provider id."""

        if kind is CredentialKind.API_KEY:
            return await self.resolve_api_key(provider, tenant_id)
        supported = ", ".join(kind.value for kind in CredentialKind)
        raise ValueError(f"Unsupported credential kind {kind!r}. Supported kinds: {supported}")

    async def resolve_api_key(self, provider: str, tenant_id: str | None = None) -> ResolvedCredential:
        """Resolve an API-key credential with tenant-then-platform fallback."""

        return await self.external_api_key_service.resolve_api_key_credential(tenant_id, provider)


@cache
def get_credential_resolver() -> CredentialResolver:
    return CredentialResolver()
