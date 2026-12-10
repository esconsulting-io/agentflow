"""Private in-memory authority for one explicitly accepted member OAuth continuation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import sqlalchemy as sa

from framework.context import tool_context
from framework.database import connection
from framework.database.connection import tenant_session_scope
from framework.database.migration_models import visible_root_message_sql
from framework.integrations.action_completion import integration_follow_up_call_id
from framework.integrations.action_requests import parse_action_request_id

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from framework.mcp.credentials import McpCredentialRecord
    from framework.tools.runtime_context import ToolRuntimeContext


@dataclass(frozen=True, slots=True)
class _OAuthContinuationAuthority:
    tenant_id: str
    user_id: str
    agent_id: str
    conversation_id: str
    server_id: str
    grant_id: str
    root_call_id: str

    def permits_context(self, runtime: ToolRuntimeContext, server_id: str) -> bool:
        return (
            runtime.identity.tenant_id == self.tenant_id
            and runtime.identity.user_id == self.user_id
            and runtime.identity.agent_id == self.agent_id
            and runtime.conversation.conversation_id == self.conversation_id
            and runtime.execution.root_call_id == self.root_call_id
            and server_id == self.server_id
        )

    def permits_credential(self, credential: McpCredentialRecord) -> bool:
        return (
            credential.status == "active"
            and credential.user_id == self.user_id
            and credential.server_id == self.server_id
            and str(credential.oauth_grant_id) == self.grant_id
        )


async def _mint_oauth_continuation_authority(
    *, request_id: str, conversation_id: str, root_call_id: str, session: AsyncSession | None = None
) -> _OAuthContinuationAuthority | None:
    """Revalidate durable human consent once per worker turn; never accept wire authority."""

    principal = tool_context.get_auth_principal()
    tenant_id = connection.get_current_tenant()
    if (
        principal is None
        or not principal.is_internal_proxy
        or principal.principal_kind != "human"
        or tenant_id is None
        or principal.tenant_name != tenant_id
        or root_call_id != integration_follow_up_call_id(request_id)
    ):
        return None
    # Completed actions retain the bound grant and ready descriptor after short-lived OAuth flow cleanup.
    async with tenant_session_scope(session) as scoped:
        row = (
            await scoped.execute(
                sa.text(f"""
            SELECT action.agent_id, credential.server_id, credential.oauth_grant_id
            FROM integration_action_requests action
            JOIN LATERAL jsonb_array_elements(action.entries) AS ready(entry)
              ON ready.entry->>'entry_id' = action.resolved_entry_id
              AND ready.entry->>'family' = 'mcp' AND ready.entry->>'state' = 'ready'
            JOIN mcp_credentials credential ON credential.server_id = CAST(ready.entry->>'server_id' AS uuid)
              AND credential.user_id = action.user_id AND credential.credential_scope = 'user'
              AND credential.status = 'active' AND credential.auth_type = 'oauth'
              AND credential.oauth_grant_id = action.credential_grant_id
            WHERE action.id = :id AND action.user_id = :user_id
              AND action.conversation_id = :conversation_id
              AND action.resolved_at IS NOT NULL AND action.dismissed_at IS NULL
              AND action.action_flow_id IS NOT NULL AND action.action_entry_id = action.resolved_entry_id
              AND NOT EXISTS (
                SELECT 1 FROM conversation_parts newer
                WHERE newer.conversation_id = action.conversation_id AND newer.part_type = 'user'
                  AND newer.seq > action.original_user_seq AND {visible_root_message_sql("newer")}
              )
        """),  # noqa: S608  # QRY-5[sql-builder]: visible_root_message_sql('newer') returns a fixed predicate for a literal alias
                {
                    "id": parse_action_request_id(request_id),
                    "user_id": principal.user_id,
                    "conversation_id": conversation_id,
                },
            )
        ).first()
    if row is None:
        return None
    return _OAuthContinuationAuthority(
        tenant_id,
        principal.user_id,
        row.agent_id,
        conversation_id,
        str(row.server_id),
        str(row.oauth_grant_id),
        root_call_id,
    )
