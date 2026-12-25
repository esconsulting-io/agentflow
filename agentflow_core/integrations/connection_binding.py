"""Bind declared member accounts and workspace providers before a tool call."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from agentflow_core.connections.availability import unmet_reason
from agentflow_core.connections.requirements import Connection, ConnectionRequiredError, MissingConnection
from agentflow_core.connections.runtime import ToolConnections, _Binding, _missing
from agentflow_core.connections.store import default_user_connections
from agentflow_core.connections.workspace_keys import (
    WorkspaceApiKey,
    WorkspaceApiKeyUnavailable,
    resolve_workspace_api_keys,
)
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.exceptions import ToolError
from agentflow_core.integrations.web_search import WebSearchProviderUnresolved, resolve_web_search_provider
from agentflow_core.provider_catalog.integrations import (
    CONNECTION_PROVIDERS,
    integration_error_details,
)
from agentflow_core.settings.tenant_web_search import get_tenant_web_search_provider
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def _configuration_error(tool_name: str, message: str, *, details: dict[str, str]) -> ToolError:
    return ToolError(
        message,
        tool_name=tool_name,
        details=details,
        is_retryable=False,
        error_type="CONFIGURATION_ERROR",
    )


async def _selected_provider(tool_name: str, capability: str) -> str:
    """The provider the workspace uses for a selectable capability (only ``web_search`` exists)."""

    if capability != "web_search":
        raise ValueError(f"No provider selection exists for capability {capability!r}")
    tenant = get_current_tenant()
    try:
        return await resolve_web_search_provider(await get_tenant_web_search_provider(), tenant_id=tenant)
    except WebSearchProviderUnresolved as exc:
        details = (
            integration_error_details(exc.integration_id)
            if exc.integration_id is not None
            else {"capability": capability}
        )
        raise _configuration_error(tool_name, str(exc), details=details) from exc


async def _bind_workspace_keys(
    tool_name: str, requirements: tuple[Connection, ...], *, session: AsyncSession | None = None
) -> dict[str, WorkspaceApiKey]:
    provider_by_key: dict[str, str] = {}
    for requirement in requirements:
        if requirement.provider is not None:
            provider_by_key[requirement.key] = requirement.provider
        else:
            provider_by_key[requirement.key] = await _selected_provider(tool_name, requirement.capabilities[0])
    async with session_scope(await get_database(), session) as scoped:
        resolved = await resolve_workspace_api_keys(scoped, provider_ids=tuple(dict.fromkeys(provider_by_key.values())))
    keys: dict[str, WorkspaceApiKey] = {}
    for key, provider_id in provider_by_key.items():
        result = resolved[provider_id]
        if isinstance(result, WorkspaceApiKeyUnavailable):
            raise _configuration_error(
                tool_name,
                f"{str(result).removesuffix('.')}; tell the user an admin can add one in Integrations settings. "
                "Do not retry.",
                details=integration_error_details(provider_id),
            )
        keys[key] = result
    return keys


class _ConnectionIdentity(Protocol):
    @property
    def tenant_id(self) -> str | None: ...

    @property
    def account_user_id(self) -> str | None: ...


class _ConnectionRuntime(Protocol):
    @property
    def identity(self) -> _ConnectionIdentity: ...


async def bind_tool_connections(
    *, tool_name: str, requirements: tuple[Connection, ...], runtime: _ConnectionRuntime
) -> ToolConnections:
    """Resolve every requirement: the invoking member's default account for each ``owner="user"`` one, or raise
    ``ConnectionRequiredError``; then the workspace key for each ``owner="workspace"`` one, or raise a
    ``CONFIGURATION_ERROR``."""
    if not requirements:
        raise ValueError("bind_tool_connections requires at least one requirement")
    tenant = get_current_tenant()
    if not tenant or (runtime.identity.tenant_id is not None and runtime.identity.tenant_id != tenant):
        raise ToolError(
            f"{tool_name} cannot resolve connections outside its tenant.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="MISSING_CONTEXT",
        )
    member_requirements = tuple(requirement for requirement in requirements if requirement.owner == "user")
    workspace_requirements = tuple(requirement for requirement in requirements if requirement.owner == "workspace")
    bindings = await _bind_member_accounts(tool_name, member_requirements, runtime) if member_requirements else {}
    api_keys = await _bind_workspace_keys(tool_name, workspace_requirements) if workspace_requirements else {}
    return ToolConnections(tool_name=tool_name, bindings=bindings, api_keys=api_keys)


async def _bind_member_accounts(
    tool_name: str,
    requirements: tuple[Connection, ...],
    runtime: _ConnectionRuntime,
    *,
    session: AsyncSession | None = None,
) -> dict[str, _Binding]:
    # A tool can outlive its provider being turned off; its requirement is then unavailable, never resolved.
    manifests = {requirement.key: CONNECTION_PROVIDERS.get(requirement.key) for requirement in requirements}
    disabled = tuple(
        _missing(
            requirement, reason=unmet_reason(requirement.capabilities, None, provider_registered=False), record=None
        )
        for requirement in requirements
        if manifests[requirement.key] is None
    )
    if disabled:
        raise ConnectionRequiredError(tool_name=tool_name, missing=disabled)
    owner_user_id = runtime.identity.account_user_id
    if owner_user_id is None:
        raise ConnectionRequiredError(
            tool_name=tool_name,
            missing=tuple(
                _missing(requirement, reason="no_personal_account", record=None) for requirement in requirements
            ),
        )
    async with session_scope(await get_database(), session) as scoped:
        records = await default_user_connections(
            scoped,
            owner_user_id=owner_user_id,
            provider_ids=tuple(requirement.key for requirement in requirements),
        )
    missing: list[MissingConnection] = []
    bindings: dict[str, _Binding] = {}
    for requirement in requirements:
        manifest = manifests[requirement.key]
        if manifest is None:
            raise ValueError(f"Provider {requirement.key!r} is not registered")
        record = records.get(requirement.key)
        reason = unmet_reason(requirement.capabilities, record, provider_registered=True)
        if reason is not None or record is None:
            missing.append(_missing(requirement, reason=reason, record=record))
        else:
            spec = manifest.connection
            if spec is None:
                raise ValueError(f"Provider {requirement.key!r} has no connection section")
            bindings[requirement.key] = _Binding(requirement=requirement, manifest=manifest, spec=spec, record=record)
    if missing:
        raise ConnectionRequiredError(tool_name=tool_name, missing=tuple(missing))
    return bindings
