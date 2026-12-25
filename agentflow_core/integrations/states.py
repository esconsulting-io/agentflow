"""Batched integration availability and role-aware actions; no network calls on reads."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, cast

import sqlalchemy as sa
from sqlalchemy import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_catalog.access import agent_is_accessible
from agentflow_core.connections.availability import unmet_reason
from agentflow_core.connections.store import ConnectionRecord, default_user_connections
from agentflow_core.database.proposed_assignments import assignment_text
from agentflow_core.execution.scoped_runtime import runtime_resource_is_enabled
from agentflow_core.identity.authorization import principal_is_tenant_admin
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.provider_catalog.directory import DirectoryEntry, get_integration_directory
from agentflow_core.provider_catalog.integrations import CONNECTION_PROVIDERS
from agentflow_core.tool_catalog import registered_tools


class UnknownIntegrationEntry(ValueError):
    """A requested directory entry is no longer visible to this caller."""


IntegrationState = Literal[
    "ready",
    "not_connected",
    "needs_reauth",
    "missing_capabilities",
    "connecting",
    "failed",
    "not_on_agent",
    "not_installed",
]
IntegrationActionKind = Literal[
    "connect", "reconnect", "grant_access", "retry", "add_to_agent", "set_up", "request_access"
]


@dataclass(frozen=True, slots=True)
class IntegrationAction:
    kind: IntegrationActionKind
    label: str
    href: str | None = None

    def to_wire(self) -> dict:
        fields = {"kind": self.kind, "label": self.label}
        if self.href is not None:
            fields["href"] = self.href
        return fields


@dataclass(frozen=True, slots=True)
class IntegrationEntryState:
    entry: DirectoryEntry
    state: IntegrationState
    account_label: str | None
    missing_capabilities: tuple[str, ...]
    actions: tuple[IntegrationAction, ...]

    @property
    def entry_id(self) -> str:
        return self.entry.entry_id

    @property
    def display_name(self) -> str:
        return self.entry.display_name

    def to_wire(self) -> dict:
        return {
            **self.entry.to_wire(),
            "state": self.state,
            "account_label": self.account_label,
            "missing_capabilities": self.missing_capabilities,
            "actions": [action.to_wire() for action in self.actions],
        }


def integration_actions(
    state: IntegrationState,
    *,
    owner: str,
    can_manage: bool,
    is_admin: bool,
    agent_id: str,
    server_id: str | None,
    catalog_id: str | None,
) -> tuple[IntegrationAction, ...]:
    settings = f"/agent-configuration/agents?agent={agent_id}"
    request = IntegrationAction("request_access", "Ask an admin", settings)
    if state in {"ready", "connecting"}:
        return ()
    if state == "not_installed":
        return (
            (
                IntegrationAction(
                    "set_up", "Set up", f"/agent-configuration/tools?section=mcp-servers&catalog_id={catalog_id}"
                ),
            )
            if is_admin
            else (request,)
        )
    if state == "not_on_agent":
        return (IntegrationAction("add_to_agent", "Add to this agent"),) if can_manage else (request,)
    if state == "failed":
        return (IntegrationAction("retry", "Retry"),)
    if owner == "workspace":
        return (
            (
                IntegrationAction(
                    "set_up", "Set up", f"/agent-configuration/tools?section=mcp-servers&server_id={server_id}"
                ),
            )
            if is_admin
            else (request,)
        )
    if state == "needs_reauth":
        return (IntegrationAction("reconnect", "Reconnect"),)
    if state == "missing_capabilities":
        return (IntegrationAction("grant_access", "Grant access"),)
    return (IntegrationAction("connect", "Connect"),)


async def _agent_tool_requirements(session: AsyncSession, agent_id: str) -> tuple[dict[str, set[str]], set[str]]:
    """Return the agent's assigned tools' user connection requirements and the MCP servers they come from."""
    tools = (
        (
            await session.execute(
                assignment_text("""
        SELECT tool.name, tool.source, tool.configuration
        FROM agent_tools AS assignment JOIN tools AS tool ON tool.id = assignment.tool_id
        WHERE assignment.agent_id = :agent_id AND assignment.archived_at IS NULL
          AND tool.available AND tool.archived_at IS NULL
    """),
                {"agent_id": agent_id},
            )
        )
        .mappings()
        .all()
    )
    requirements: dict[str, set[str]] = {}
    assigned_servers: set[str] = set()
    for row in tools:
        registry = registered_tools.value
        tool = registry.get_tool(row["name"]) if registry is not None else None
        if tool is not None:
            for requirement in tool.connection_requirements:
                if requirement.owner == "user" and requirement.provider is not None:
                    requirements.setdefault(requirement.provider, set()).update(requirement.capabilities)
        if row["source"] == "mcp_server":
            assigned_servers.add(row["configuration"]["mcp"]["server_id"])
    return requirements, assigned_servers


def _entry_state(
    entry: DirectoryEntry,
    *,
    requirements: Mapping[str, set[str]],
    connections: Mapping[str, ConnectionRecord],
    assigned_servers: set[str],
    pending_imports: set[str],
    credentials: Mapping[tuple[str, str], RowMapping],
    failure: RowMapping | None,
) -> tuple[IntegrationState, str | None, tuple[str, ...]]:
    """Return one entry's state, connection label and missing capabilities."""
    state: IntegrationState
    missing: tuple[str, ...] = ()
    label = None
    if entry.family == "connection":
        provider_id = cast(str, entry.provider_id)
        record = connections.get(provider_id)
        required = requirements.get(provider_id, set())
        reason = unmet_reason(required, record, provider_registered=True)
        label = record.label if record is not None else None
        missing = tuple(
            capability
            for capability in CONNECTION_PROVIDERS[provider_id].capabilities
            if capability in required and (record is None or capability not in record.granted_capabilities)
        )
        state = (
            "not_on_agent"
            if provider_id not in requirements
            else (
                "ready"
                if reason is None
                else "needs_reauth"
                if reason == "needs_reauth"
                else "missing_capabilities"
                if reason == "missing_capabilities"
                else "not_connected"
            )
        )
    elif entry.server_id is None:
        state = "not_installed"
    elif entry.server_id not in assigned_servers:
        state = "not_on_agent"
    elif entry.auth_type == "none":
        state = "ready"
    else:
        scope = "user" if entry.auth_type == "oauth" else "tenant"
        credential = credentials.get((entry.server_id, scope))
        state = (
            "not_connected"
            if credential is None or credential["status"] == "disabled"
            else (
                "needs_reauth"
                if credential["status"] == "needs_reauth"
                else "connecting"
                if credential["status"] == "pending_projection" or entry.server_id in pending_imports
                else "ready"
            )
        )
    if state == "ready" and failure is not None:
        if failure["reason"] == "missing_capabilities":
            state = "missing_capabilities"
            missing = tuple(failure["missing_capabilities"])
        elif failure["reason"] == "needs_reauth":
            state = "needs_reauth"
        elif failure["recent"] and failure["consecutive_failures"] >= 3:
            state = "failed"
    return state, label, missing


async def resolve_integration_states(
    session: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    agent_id: str,
    entry_ids: Sequence[str] | None = None,
    include_installed_alternatives: bool = True,
    allow_missing_entries: bool = False,
) -> list[IntegrationEntryState]:
    """Resolve actual installed choices in at most seven reads; suggestions explicitly use preferred choices only."""
    agent = (
        (
            await session.execute(
                sa.text("SELECT name, created_by_user_id, archived_at IS NULL AS is_active FROM agents WHERE id = :id"),
                {"id": agent_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if agent is None or not agent["is_active"]:
        raise LookupError("Agent not found")
    if not agent_is_accessible(agent["name"], principal):
        raise PermissionError("You cannot use this agent")
    directory = tuple(
        entry
        for entry in await get_integration_directory(
            session, include_installed_alternatives=include_installed_alternatives
        )
        if entry.server_id is None
        or runtime_resource_is_enabled(
            principal, resource_type="mcp_server", resource_id=entry.server_id, resource_name=entry.display_name
        )
    )
    by_id = {entry.entry_id: entry for entry in directory}
    if entry_ids is not None:
        unknown = sorted(set(entry_ids) - by_id.keys())
        if unknown and not allow_missing_entries:
            raise UnknownIntegrationEntry(f"Unknown integration entries: {unknown}. Valid entries: {sorted(by_id)}")
        selected = set(entry_ids)
        directory = tuple(entry for entry in directory if entry.entry_id in selected)
    requirements, assigned_servers = await _agent_tool_requirements(session, agent_id)
    explicit_assignments = (
        (
            await session.execute(
                sa.text(
                    "SELECT server_id, initial_import_pending FROM agent_mcp_servers "
                    "WHERE agent_id = :agent_id AND archived_at IS NULL"
                ),
                {"agent_id": agent_id},
            )
        )
        .mappings()
        .all()
    )
    assigned_servers.update(str(row["server_id"]) for row in explicit_assignments)
    pending_imports = {str(row["server_id"]) for row in explicit_assignments if row["initial_import_pending"]}
    if entry_ids is None:
        directory = tuple(
            entry for entry in directory if entry.provider_id in requirements or entry.server_id in assigned_servers
        )
    provider_ids = tuple(entry.provider_id for entry in directory if entry.provider_id is not None)
    connections = (
        await default_user_connections(session, owner_user_id=principal.user_id, provider_ids=provider_ids)
        if provider_ids
        else {}
    )
    server_ids = [entry.server_id for entry in directory if entry.server_id is not None]
    credential_rows = (
        (
            await session.execute(
                sa.text("""
        SELECT server_id, credential_scope,
          CASE WHEN auth_type = 'oauth' AND status = 'active' AND refreshable IS FALSE
                    AND token_expires_at <= now()
               THEN 'needs_reauth' ELSE status END AS status
        FROM mcp_credentials
        WHERE server_id = ANY(CAST(:ids AS uuid[]))
          AND ((credential_scope = 'user' AND user_id = :user_id) OR credential_scope = 'tenant')
    """),
                {"ids": server_ids, "user_id": principal.user_id},
            )
        )
        .mappings()
        .all()
        if server_ids
        else []
    )
    credentials = {(str(row["server_id"]), row["credential_scope"]): row for row in credential_rows}
    ledger = {
        row["entry_id"]: row
        for row in (
            await session.execute(
                sa.text("""
        SELECT entry_id, reason, missing_capabilities, consecutive_failures,
               last_failure_at > now() - interval '5 minutes' AS recent
        FROM integration_failure_ledger WHERE user_id = :user_id AND agent_id = :agent_id AND entry_id = ANY(:ids)
    """),
                {"user_id": principal.user_id, "agent_id": agent_id, "ids": [entry.entry_id for entry in directory]},
            )
        ).mappings()
    }
    is_admin = principal_is_tenant_admin(principal)
    can_manage = is_admin or agent["created_by_user_id"] == principal.user_id
    states: list[IntegrationEntryState] = []
    for entry in directory:
        state, label, missing = _entry_state(
            entry,
            requirements=requirements,
            connections=connections,
            assigned_servers=assigned_servers,
            pending_imports=pending_imports,
            credentials=credentials,
            failure=ledger.get(entry.entry_id),
        )
        states.append(
            IntegrationEntryState(
                entry,
                state,
                label,
                missing,
                integration_actions(
                    state,
                    owner=entry.owner,
                    can_manage=can_manage,
                    is_admin=is_admin,
                    agent_id=agent_id,
                    server_id=entry.server_id,
                    catalog_id=entry.catalog_id,
                ),
            )
        )
    return states
