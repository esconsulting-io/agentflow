"""
Context system for prompt variable resolution and tool execution context.

Provides structured access to user and Salesforce data for use in agent prompts,
with lazy loading, caching, and integration with existing Salesforce tools.

Also provides request-scoped context management for tools (bearer tokens, tenant info).

Usage (Import time - uses defaults):
    from framework.context import context

    PROMPT = f"User: {context.user.name} ({context.user.role})"

Usage (Runtime - loads real data):
    from framework.context import context

    # In agent initialization
    await context.load_async()  # Fetches real data
    prompt = f"User: {context.user.name}"  # Now has real data

Per-request context:
    from framework.context import create_context

    ctx = create_context(user_id="user123")
    await ctx.load_async()
    prompt = f"User: {ctx.user.name}"

Tool execution context:
    from framework.context.tool_context import get_bearer_token, get_tenant_context
"""

from framework.context.context import PromptContext, context, create_context
from framework.context.models import SalesforceContext, UserContext
from framework.context.tool_context import (
    clear_context,
    get_bearer_token,
    get_tenant_context,
    get_tenant_id,
    get_user_id,
    set_bearer_token,
    set_full_context,
    set_tenant_context,
)

__all__ = [
    # Main context interface
    "context",
    "create_context",
    "PromptContext",
    # Data models
    "UserContext",
    "SalesforceContext",
    # Tool execution context
    "get_bearer_token",
    "set_bearer_token",
    "get_tenant_context",
    "set_tenant_context",
    "get_tenant_id",
    "get_user_id",
    "clear_context",
    "set_full_context",
]
