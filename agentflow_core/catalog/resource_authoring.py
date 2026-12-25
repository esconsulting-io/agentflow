"""Application-owned catalog operations exposed to the resource author: tenant admins author every kind, and
signed-in members author tools and agents."""

from collections.abc import Awaitable, Callable
from typing import Literal

from pydantic import JsonValue

from agentflow_core.context.tool_context import get_auth_principal
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.exceptions import ToolError
from agentflow_core.identity.authorization import (
    principal_can_administer_agent_resources,
    principal_can_author_agent_resources,
)
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.startup_slot import StartupSlot

ResourceType = Literal["skill", "tool", "agent", "guardrail", "artifact_type", "prompt_block", "knowledge_base"]
ResourceOperation = Literal["read", "create", "update", "delete"]
# The kinds a signed-in member authors; each operation's own owner and visibility checks then apply.
MEMBER_AUTHORED_RESOURCES: frozenset[ResourceType] = frozenset({"tool", "agent"})
ResourceHandler = Callable[
    [ResourceOperation, ResourceType, str | None, dict[str, JsonValue], AuthenticatedPrincipal],
    Awaitable[dict[str, JsonValue]],
]
resource_authoring_handler_slot: StartupSlot[ResourceHandler] = StartupSlot(
    missing="The application has not registered resource authoring."
)


def register_resource_authoring_handler(handler: ResourceHandler) -> None:
    """Bind the API application's existing catalog operations at startup."""
    resource_authoring_handler_slot.set(handler)


async def execute_resource_operation(
    operation: ResourceOperation,
    resource_type: ResourceType,
    resource_id: str | None = None,
    definition: dict[str, JsonValue] | None = None,
) -> dict[str, JsonValue]:
    principal = get_auth_principal()
    if not principal_can_administer_agent_resources(principal):
        if not principal_can_author_agent_resources(principal):
            raise ToolError("Resource authoring requires a signed-in user.", error_type="FORBIDDEN")
        if resource_type not in MEMBER_AUTHORED_RESOURCES:
            raise ToolError(
                f"Only a tenant admin can author {resource_type} resources; members author tools and agents.",
                error_type="FORBIDDEN",
            )
    if principal is not None and principal.tenant_name != get_current_tenant():
        raise ToolError("Resource authoring requires the authenticated tenant context.", error_type="FORBIDDEN")
    handler = resource_authoring_handler_slot.value
    if handler is None:
        raise ToolError("The application has not registered resource authoring.", error_type="UNAVAILABLE")
    assert principal is not None
    return await handler(operation, resource_type, resource_id, {} if definition is None else definition, principal)
