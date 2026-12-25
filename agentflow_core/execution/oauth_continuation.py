"""Process-local authority for a single interactive OAuth continuation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from agentflow_core.execution.runtime_context import ToolRuntimeContext
    from agentflow_core.mcp_contract import McpCredentialStatus


class GrantIdentity(Protocol):
    """The grant metadata needed to verify a continuation, independent of its payload."""

    @property
    def status(self) -> McpCredentialStatus: ...

    @property
    def user_id(self) -> str | None: ...

    @property
    def server_id(self) -> str: ...

    @property
    def oauth_grant_id(self) -> str | None: ...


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

    def permits_credential(self, credential: GrantIdentity) -> bool:
        return (
            credential.status == "active"
            and credential.user_id == self.user_id
            and credential.server_id == self.server_id
            and str(credential.oauth_grant_id) == self.grant_id
        )
