from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from framework.integrations.credential_resolver import CredentialResolver
from framework.integrations.credentials import (
    CredentialFallbackPolicy,
    CredentialKind,
    CredentialSource,
    ResolvedCredential,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.asyncio
async def test_credential_resolver_delegates_api_key_resolution() -> None:
    resolved = ResolvedCredential(
        kind=CredentialKind.API_KEY,
        provider_id="perplexity",
        source=CredentialSource.TENANT,
        fallback_policy=CredentialFallbackPolicy.TENANT_THEN_PLATFORM,
        integration_id="perplexity",
        field_id="api_key",
        secret_value="tenant-pplx",
    )
    service = AsyncMock()
    service.resolve_api_key_credential = AsyncMock(return_value=resolved)
    resolver = CredentialResolver(external_api_key_service=service)

    assert await resolver.resolve(kind=CredentialKind.API_KEY, provider="perplexity", tenant_id="tenant-a") == resolved
    assert await resolver.resolve_api_key("perplexity", "tenant-a") == resolved
    assert service.resolve_api_key_credential.await_args_list[0].args == ("tenant-a", "perplexity")
    assert service.resolve_api_key_credential.await_args_list[1].args == ("tenant-a", "perplexity")
