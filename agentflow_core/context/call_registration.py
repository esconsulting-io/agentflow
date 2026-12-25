"""Capture request ownership before registering a cancellable call."""

import asyncio

from agentflow_core.cancellation import register_owned_call
from agentflow_core.context.tool_context import get_tenant_context


async def register_call(
    call_id: str,
    *,
    tenant: str | None = None,
    user_id: str | None = None,
    require_distributed: bool = False,
) -> asyncio.Event:
    """Fill each missing owner field independently from the current request."""
    if tenant is None or user_id is None:
        ctx_tenant, ctx_user = get_tenant_context()
        if tenant is None:
            tenant = ctx_tenant
        if user_id is None:
            user_id = ctx_user
    return await register_owned_call(call_id, tenant=tenant, user_id=user_id, require_distributed=require_distributed)
