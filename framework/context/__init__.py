"""
Context system for prompt variable resolution.

Provides structured access to user and Salesforce data for use in agent prompts,
with lazy loading, caching, and integration with existing Salesforce tools.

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
"""

from framework.context.context import PromptContext, context, create_context
from framework.context.models import SalesforceContext, UserContext

__all__ = [
    # Main context interface
    "context",
    "create_context",
    "PromptContext",
    # Data models
    "UserContext",
    "SalesforceContext",
]
