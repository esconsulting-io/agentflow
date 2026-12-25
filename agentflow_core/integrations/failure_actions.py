"""One integration action contract for owned connection and MCP tool failures."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa

from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.database.connection import get_database
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_context import ToolRuntimeContext
from agentflow_core.integrations.action_requests import offer_integrations
from agentflow_core.integrations.attention import record_unattended_integration_attention
from agentflow_core.integrations.failure_ledger import record_integration_failure
from agentflow_core.mcp.credentials import McpCredentialError
from agentflow_core.mcp.errors import McpClientError
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.directory import get_integration_directory
from agentflow_core.utils.db_session import session_scope, write_scope

logger = get_logger()
_AUTH_ERRORS = frozenset(
    {
        "MCP_AUTH_REQUIRED",
        "MCP_REAUTH_REQUIRED",
        "MCP_SCOPE_STEP_UP_REQUIRED",
        "MCP_INTERACTIVE_AUTH_REQUIRED",
        "CONNECTION_REQUIRED",
    }
)
_TRANSPORT_ERRORS = frozenset(
    {
        "MCP_TIMEOUT",
        "MCP_EXECUTION_ERROR",
        "MCP_OUTPUT_SCHEMA_INVALID",
        "MCP_OUTPUT_SCHEMA_MISSING",
        "CONNECTION_REQUEST_FAILED",
        "CONNECTION_PROVIDER_ERROR",
    }
)


async def integration_action_for_failure(error: ToolError, *, runtime: ToolRuntimeContext) -> dict[str, Any] | None:
    """Record concrete provider evidence, then offer only entries needing a member action."""
    if error.error_type not in _AUTH_ERRORS | _TRANSPORT_ERRORS:
        return None
    principal = get_auth_principal()
    if principal is None or runtime.identity.user_id != principal.user_id:
        return None
    if runtime.identity.user_id is None or runtime.identity.agent_id is None:
        return None
    cause: BaseException | None = error
    credential_failure = False
    transport_failure = False
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        credential_failure = credential_failure or isinstance(cause, McpCredentialError)
        transport_failure = transport_failure or isinstance(cause, McpClientError)
        cause = cause.__cause__
    if error.error_type == "MCP_EXECUTION_ERROR" and not (credential_failure or transport_failure):
        return None
    details = error.details
    if not isinstance(details, dict):
        return None
    provider_ids = set()
    server_id = details.get("server_id")
    missing = details.get("connection_required")
    if isinstance(missing, list):
        provider_ids.update(
            item["provider_id"]
            for item in missing
            if isinstance(item, dict) and isinstance(item.get("provider_id"), str)
        )
    if isinstance(details.get("provider_id"), str):
        provider_ids.add(details["provider_id"])
    if not provider_ids and not isinstance(server_id, str):
        return None
    # A provider HTTP 4xx response is a request or policy refusal, not a transport outage.
    if error.error_type == "CONNECTION_PROVIDER_ERROR" and not (
        isinstance(details.get("http_status"), int) and details["http_status"] >= 500
    ):
        return None
    # Boundary: the read, the attention record, the failure evidence and the offer are separate transactions.
    async with session_scope(await get_database(), None) as session:
        entries = [
            entry
            for entry in await get_integration_directory(session, include_installed_alternatives=True)
            if (entry.family == "connection" and entry.provider_id in provider_ids)
            or (entry.family == "mcp" and entry.server_id == server_id)
        ]
    if not entries:
        return None
    entries = entries[:3]
    if error.error_type == "MCP_INTERACTIVE_AUTH_REQUIRED":
        await record_unattended_integration_attention(
            principal=principal, runtime=runtime, entry_ids=[entry.entry_id for entry in entries]
        )
        return None
    async with write_scope(await get_database(), None) as session:
        for entry in entries:
            if error.error_type == "MCP_SCOPE_STEP_UP_REQUIRED":
                scopes = details.get("required_scopes")
                if not isinstance(scopes, str) or not scopes:
                    raise ValueError("MCP scope step-up has no required scopes")
                await record_integration_failure(
                    session,
                    user_id=principal.user_id,
                    entry_id=entry.entry_id,
                    agent_id=runtime.identity.agent_id,
                    conversation_id=runtime.conversation.conversation_id,
                    reason="missing_capabilities",
                    missing_capabilities=scopes.split(" "),
                )
            elif error.error_type == "MCP_REAUTH_REQUIRED":
                await record_integration_failure(
                    session,
                    user_id=principal.user_id,
                    entry_id=entry.entry_id,
                    reason="needs_reauth",
                    agent_id=runtime.identity.agent_id,
                    conversation_id=runtime.conversation.conversation_id,
                )
            elif error.error_type in _AUTH_ERRORS or credential_failure:
                requirement = (
                    next(
                        (
                            item
                            for item in missing
                            if isinstance(item, dict) and item.get("provider_id") == entry.provider_id
                        ),
                        None,
                    )
                    if isinstance(missing, list)
                    else None
                )
                missing_reason = requirement["reason"] if requirement is not None else "not_connected"
                missing_capabilities = (
                    requirement["capabilities"]
                    if requirement is not None and missing_reason == "missing_capabilities"
                    else ()
                )
                reason = (
                    "needs_reauth"
                    if missing_reason == "needs_reauth"
                    else ("missing_capabilities" if missing_reason == "missing_capabilities" else "not_connected")
                )
                await record_integration_failure(
                    session,
                    user_id=principal.user_id,
                    entry_id=entry.entry_id,
                    agent_id=runtime.identity.agent_id,
                    conversation_id=runtime.conversation.conversation_id,
                    reason=reason,
                    missing_capabilities=missing_capabilities,
                )
            elif error.error_type in _TRANSPORT_ERRORS:
                await record_integration_failure(
                    session,
                    user_id=principal.user_id,
                    entry_id=entry.entry_id,
                    agent_id=runtime.identity.agent_id,
                    conversation_id=runtime.conversation.conversation_id,
                    reason="protocol"
                    if error.error_type in {"MCP_OUTPUT_SCHEMA_INVALID", "MCP_OUTPUT_SCHEMA_MISSING"}
                    else "transport",
                )
    if not runtime.client.interactive or runtime.client.automated or runtime.client.goal_unattended:
        return None
    offer = await offer_integrations(
        principal=principal,
        runtime=runtime,
        entry_ids=[entry.entry_id for entry in entries],
        topic=entries[0].topic,
        trigger="user_asked",
        origin="tool_failure",
    )
    return offer.payload


async def best_effort_integration_action(error: ToolError, *, runtime: ToolRuntimeContext) -> dict[str, Any] | None:
    """Card infrastructure must not replace the original provider error with a second failure."""
    try:
        return await integration_action_for_failure(error, runtime=runtime)
    except Exception as exc:  # noqa: BLE001 - preserve the primary tool error; diagnostics record the separate card failure
        logger.warning(
            "Integration action could not be prepared",
            event="integration.action.failure_card_failed",
            data={"error_type": type(exc).__name__, "tool_error_type": error.error_type},
            exc_info=True,
        )
        return None


async def clear_integration_transport_failures(
    *, user_id: str | None, agent_id: str | None, entry_ids: Sequence[str]
) -> None:
    """Semantic success clears outage/missing-account evidence; auth hints wait for proven consent."""
    if user_id is None or agent_id is None or not entry_ids:
        return
    try:
        # Boundary: the failure is swallowed below, so it must never poison a caller's transaction.
        async with write_scope(await get_database(), None) as session:
            await session.execute(
                sa.text(
                    "DELETE FROM integration_failure_ledger WHERE user_id = :user_id AND agent_id = :agent_id "
                    "AND entry_id = ANY(CAST(:ids AS VARCHAR(128)[])) "
                    "AND reason IN ('transport','protocol','not_connected')"
                ),
                {"user_id": user_id, "agent_id": agent_id, "ids": sorted(set(entry_ids))},
            )
    except Exception as exc:  # noqa: BLE001 - failure bookkeeping must never turn an executed provider write into a failure
        logger.warning(
            "Integration outage evidence could not be cleared",
            event="integration.action.success_record_failed",
            data={"error_type": type(exc).__name__},
            exc_info=True,
        )
