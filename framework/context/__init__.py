"""
Request-scoped context management for tool execution.

Provides bearer tokens, tenant IDs, and user IDs via Python contextvars
for thread-safe, async-safe propagation through the execution stack.

Usage:
    from framework.context.tool_context import get_bearer_token, get_tenant_context
"""

from framework.context.tool_context import (
    apply_tool_approval_policy,
    bind_resource_scopes_from_request_context,
    bind_tool_approval_policies_from_request_context,
    clear_context,
    get_agent_id,
    get_agent_name,
    get_bearer_token,
    get_conversation_id,
    get_conversation_metadata,
    get_is_tenant_admin,
    get_tenant_context,
    get_tenant_id,
    get_tool_approval_policy,
    get_user_id,
    set_agent_id,
    set_agent_name,
    set_bearer_token,
    set_conversation_id,
    set_conversation_metadata,
    set_full_context,
    set_is_tenant_admin,
    set_tenant_context,
    set_tool_approval_policies,
)

__all__ = [
    "get_bearer_token",
    "set_bearer_token",
    "get_conversation_id",
    "set_conversation_id",
    "get_conversation_metadata",
    "set_conversation_metadata",
    "get_tenant_context",
    "set_tenant_context",
    "get_tenant_id",
    "get_user_id",
    "get_agent_id",
    "set_agent_id",
    "get_agent_name",
    "set_agent_name",
    "get_is_tenant_admin",
    "set_is_tenant_admin",
    "set_tool_approval_policies",
    "bind_resource_scopes_from_request_context",
    "bind_tool_approval_policies_from_request_context",
    "get_tool_approval_policy",
    "apply_tool_approval_policy",
    "clear_context",
    "set_full_context",
]
