"""Shared credential injection and safe connection probes for custom APIs."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from urllib.parse import urljoin

import aiohttp

from agentflow_core.connections.workspace_keys import (
    CUSTOM_API_KEY_FIELD,
    WorkspaceApiKeyUnavailable,
    resolve_tenant_workspace_api_key,
)
from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.evals.context import guard_business_egress
from agentflow_core.execution.scoped_runtime import resource_is_enabled_by_runtime_decisions, runtime_resource_decisions
from agentflow_core.integrations import custom_api_catalog
from agentflow_core.integrations.custom_api_models import (
    custom_api_storage_integration_id,
    validate_custom_api_test_config,
)
from agentflow_core.security.url_safety import PublicNetworkResolver, UnsafeUrlError, assert_url_fetch_allowed
from agentflow_core.utils.http_client import create_http_session

if TYPE_CHECKING:
    from agentflow_core.integrations.custom_api_catalog import CustomApiRuntimeDefinition


async def resolve_custom_api_key(definition: CustomApiRuntimeDefinition, tenant_id: str) -> str | None:
    # The definition has already resolved a source slug to its tenant's UUID.
    # Enforce availability here before returning either a credential or a
    # no-auth connection; do not depend on a model-facing slug-only filter.
    if not resource_is_enabled_by_runtime_decisions(
        runtime_resource_decisions(get_auth_principal()),
        resource_type="integration",
        resource_name=definition.id,
        resource_id=definition.id,
    ):
        raise CustomApiScopeDeniedError("Custom API integration is not available in this execution scope.")
    if definition.auth_type == "none":
        return None
    try:
        api_key = await resolve_tenant_workspace_api_key(
            tenant_id, provider_id=custom_api_storage_integration_id(definition.id)
        )
    except WorkspaceApiKeyUnavailable as exc:
        raise ValueError("Custom API credential is not configured") from exc
    return api_key.value(CUSTOM_API_KEY_FIELD)


class CustomApiScopeDeniedError(ValueError):
    """The canonical integration is disabled by the signed runtime policy."""


def custom_api_auth(definition: CustomApiRuntimeDefinition, key: str | None) -> tuple[dict[str, str], dict[str, str]]:
    if definition.auth_type == "none":
        return {}, {}
    if not key or "\r" in key or "\n" in key:
        raise ValueError("Custom API credential is not configured or invalid")
    if definition.auth_type == "api_key_query":
        if not definition.auth_query_param:
            raise ValueError("Custom API query parameter is not configured")
        return {}, {definition.auth_query_param: key}
    if definition.auth_type == "bearer":
        return {"Authorization": f"Bearer {key}"}, {}
    if definition.auth_type == "api_key" and definition.auth_header_name:
        return {definition.auth_header_name: key}, {}
    raise ValueError("Custom API authentication is not configured")


async def test_custom_api_connection(tenant_id: str, integration_id: str) -> tuple[bool, str | None]:

    definition = await custom_api_catalog.get_custom_api_catalog().get_runtime_definition(tenant_id, integration_id)
    if definition is None or not definition.is_active:
        return False, "Integration is not active in this tenant."
    try:
        method, path = validate_custom_api_test_config(definition.test_method, definition.test_path)
        url = urljoin(definition.base_url.rstrip("/") + "/", path.lstrip("/")) if path else definition.base_url
        await assert_url_fetch_allowed(url)
        guard_business_egress(boundary="custom_api", operation="test_connection")
        key = await resolve_custom_api_key(definition, tenant_id)
        headers, query = custom_api_auth(definition, key)
        async with (
            create_http_session(
                connector=aiohttp.TCPConnector(resolver=PublicNetworkResolver()),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as session,
            session.request(method, url, headers=headers, params=query or None, allow_redirects=False) as response,
        ):
            # Never read or return a probe body: providers can echo credentials.
            if 200 <= response.status < 300:
                return True, None
            return False, f"API returned HTTP {response.status}."
    except (aiohttp.ClientError, asyncio.TimeoutError, UnsafeUrlError, ValueError):
        return False, "Connection test failed. Check the API URL and authentication."
