"""Application-owned catalog operations exposed to the resource author only."""

from collections.abc import Awaitable, Callable
from typing import Literal

from pydantic import JsonValue

from framework.context.tool_context import get_auth_principal
from framework.database.connection import get_current_tenant
from framework.exceptions import ToolError
from framework.identity.authorization import principal_can_administer_agent_resources
from framework.identity.principal import AuthenticatedPrincipal
from framework.utils.startup_slot import StartupSlot

ResourceType = Literal["skill", "tool", "agent", "guardrail", "artifact_type", "prompt_block", "knowledge_base"]
ResourceOperation = Literal["read", "create", "update", "delete"]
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
        raise ToolError("Resource authoring requires tenant administrator permission.", error_type="FORBIDDEN")
    if principal is not None and principal.tenant_name != get_current_tenant():
        raise ToolError("Resource authoring requires the authenticated tenant context.", error_type="FORBIDDEN")
    handler = resource_authoring_handler_slot.value
    if handler is None:
        raise ToolError("The application has not registered resource authoring.", error_type="UNAVAILABLE")
    assert principal is not None
    return await handler(operation, resource_type, resource_id, {} if definition is None else definition, principal)
