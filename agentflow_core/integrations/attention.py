"""Bounded, member-owned evidence from integrations that interrupted unattended work."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_catalog.access import agent_is_accessible
from agentflow_core.conversation_access import get_accessible_conversation_ids
from agentflow_core.database.connection import get_database
from agentflow_core.execution.runtime_context import ToolRuntimeContext
from agentflow_core.execution.scoped_runtime import runtime_resource_is_enabled
from agentflow_core.identity.authorization import principal_is_tenant_admin
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.integrations.failure_ledger import record_integration_failure
from agentflow_core.integrations.states import IntegrationState, integration_actions, resolve_integration_states
from agentflow_core.provider_catalog.directory import get_integration_directory
from agentflow_core.settings.tenant_config_store import get_agent_display_name_overrides
from agentflow_core.utils.db_session import write_scope
from agentflow_core.utils.display_name import resolve_agent_display_name

MAX_INTEGRATION_ATTENTION = 100


async def record_unattended_integration_attention(
    *,
    principal: AuthenticatedPrincipal,
    runtime: ToolRuntimeContext,
    entry_ids: Sequence[str],
    include_installed_alternatives: bool = True,
    session: AsyncSession | None = None,
) -> None:
    """Persist known directory problems without making a card or follow-up request."""
    if runtime.identity.user_id != principal.user_id or runtime.identity.agent_id is None:
        return
    if not entry_ids or len(entry_ids) > 3:
        return
    async with write_scope(await get_database(), session) as scoped:
        states = await resolve_integration_states(
            scoped,
            principal=principal,
            agent_id=runtime.identity.agent_id,
            entry_ids=entry_ids,
            include_installed_alternatives=include_installed_alternatives,
        )
        for state in states:
            if state.state == "ready":
                continue
            reason = (
                "missing_capabilities"
                if state.state == "missing_capabilities"
                else ("needs_reauth" if state.state == "needs_reauth" else "not_connected")
            )
            await record_integration_failure(
                scoped,
                user_id=principal.user_id,
                entry_id=state.entry_id,
                reason=reason,
                missing_capabilities=state.missing_capabilities,
                agent_id=runtime.identity.agent_id,
                conversation_id=runtime.conversation.conversation_id,
            )


async def list_integration_attention(
    session: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    limit: int,
    exclude_connection_providers: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], bool]:
    """At most four reads for N <= 100 records; state is labelled as last observed evidence."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_INTEGRATION_ATTENTION:
        raise ValueError("Integration attention limit must be between 1 and 100")
    directory = {
        entry.entry_id: entry for entry in await get_integration_directory(session, include_installed_alternatives=True)
    }
    display_names = await get_agent_display_name_overrides(session=session)
    rows = (
        await session.execute(
            sa.text("""
        SELECT ledger.*, agent.name AS agent_name, agent.extra_metadata->>'label' AS agent_label,
               agent.created_by_user_id AS agent_owner
        FROM integration_failure_ledger ledger
        JOIN agents agent ON agent.id = ledger.agent_id AND agent.archived_at IS NULL
        WHERE ledger.user_id = :user_id
          AND (ledger.reason NOT IN ('transport', 'protocol') OR
               (ledger.consecutive_failures >= 3 AND ledger.last_failure_at > now() - interval '5 minutes'))
        ORDER BY ledger.last_failure_at DESC, ledger.entry_id, ledger.agent_id
        LIMIT :limit
    """),
            {"user_id": principal.user_id, "limit": limit + 1},
        )
    ).all()
    visible_conversations = (
        await get_accessible_conversation_ids(
            sorted({row.conversation_id for row in rows if row.conversation_id is not None}),
            principal.user_id,
            session=session,
        )
        if any(row.conversation_id is not None for row in rows)
        else set()
    )
    is_admin = principal_is_tenant_admin(principal)
    items = []
    for row in rows[:limit]:
        entry = directory.get(row.entry_id)
        if entry is None or not agent_is_accessible(row.agent_name, principal):
            continue
        if row.conversation_id is not None and row.conversation_id not in visible_conversations:
            continue
        if entry.family == "connection" and entry.provider_id in exclude_connection_providers:
            continue
        if entry.server_id is not None and not runtime_resource_is_enabled(
            principal, resource_type="mcp_server", resource_id=entry.server_id, resource_name=entry.display_name
        ):
            continue
        observed_state = (
            "needs_reauth"
            if row.reason == "needs_reauth"
            else (
                "missing_capabilities"
                if row.reason == "missing_capabilities"
                else (
                    "failed"
                    if row.reason in {"transport", "protocol"}
                    else ("not_installed" if entry.family == "mcp" and entry.server_id is None else "not_connected")
                )
            )
        )
        state = cast(IntegrationState, observed_state)
        actions = integration_actions(
            state,
            owner=entry.owner,
            can_manage=is_admin or row.agent_owner == principal.user_id,
            is_admin=is_admin,
            agent_id=row.agent_id,
            server_id=entry.server_id,
            catalog_id=entry.catalog_id,
        )
        items.append(
            {
                **entry.to_wire(),
                "state": state,
                "account_label": None,
                "missing_capabilities": row.missing_capabilities,
                "actions": [action.to_wire() for action in actions],
                "agent_id": row.agent_id,
                "agent_display_name": resolve_agent_display_name(
                    name=row.agent_name,
                    decorator_label=row.agent_label,
                    tenant_override=display_names.get(row.agent_name),
                ),
                "conversation_id": row.conversation_id,
                "since": row.last_failure_at.isoformat(),
                "observed_at": row.last_failure_at.isoformat(),
                "error_code": row.reason,
            }
        )
    return items, len(rows) > limit
