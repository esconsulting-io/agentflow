"""The current request/task tenant, as a dependency-free leaf.

``framework.database.connection`` sets it (``set_current_tenant``, ``tenant_context``) and the log handler reads it,
so logging never has to import the database layer (rulebook LAYER-2, foundation-leaves).
"""

from __future__ import annotations

from contextvars import ContextVar

CURRENT_TENANT: ContextVar[str | None] = ContextVar("agentflow_current_tenant", default=None)

# Tool execution may bind a tenant independently of the database context.
current_tenant_id: ContextVar[str | None] = ContextVar("current_tenant_id", default=None)
