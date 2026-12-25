"""One consistent catalog tool family; only ResourceAuthorAgent receives it."""

from typing import Annotated

from pydantic import Field, JsonValue

from agentflow_core import tool
from agentflow_core.catalog.resource_authoring import ResourceType, execute_resource_operation

ResourceId = Annotated[str, Field(min_length=1, max_length=255, pattern=r"^\S+$")]


@tool(
    name="read_resource",
    label="Read Resource",
    icon="book",
    cache="never",
    auth="service",
    supports_async=False,
    side_effects="none",
    description="Read a resource's complete definition and creation/update schemas. Omit resource_id to list the "
    "catalog and schemas. Read before creating or changing a resource; copy exact IDs and expected_revision.",
)
async def read_resource(resource_type: ResourceType, resource_id: ResourceId | None = None) -> dict[str, JsonValue]:
    return await execute_resource_operation("read", resource_type, resource_id)


@tool(
    name="create_resource",
    targets=("resource_type",),
    label="Create Resource",
    icon="plus",
    cache="never",
    require_approval=True,
    auth="service",
    supports_async=False,
    side_effects="once",
    operation="write",
    automated_runs=False,
    description="Create a resource after explicit approval. definition must match read_resource's create_schema. "
    "This registers the definition; it does not execute proposed tool code. Assignments must be explicit.",
)
async def create_resource(resource_type: ResourceType, definition: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return await execute_resource_operation("create", resource_type, definition=definition)


@tool(
    name="update_resource",
    targets=("resource_id",),
    label="Update Resource",
    icon="pencil_square",
    cache="never",
    require_approval=True,
    auth="service",
    supports_async=False,
    side_effects="once",
    operation="write",
    automated_runs=False,
    description="Update an existing resource after explicit approval. changes must match read_resource's "
    "update_schema. Read first; include expected_revision where supported. For skill files use files to add/replace "
    "and delete_files to remove; preserve other files. For agent resource assignments/prompt composition use "
    'edit_settings(scope="agent", agent_id=...) instead. Omitted fields remain unchanged.',
)
async def update_resource(
    resource_type: ResourceType, resource_id: ResourceId, changes: dict[str, JsonValue]
) -> dict[str, JsonValue]:
    return await execute_resource_operation("update", resource_type, resource_id, changes)


@tool(
    name="delete_resource",
    targets=("resource_id",),
    label="Delete Resource",
    icon="trash",
    cache="never",
    require_approval=True,
    auth="service",
    supports_async=False,
    side_effects="once",
    operation="write",
    automated_runs=False,
    description="Delete/archive an existing resource after explicit approval. Read first. Pass expected_revision "
    "for prompt blocks. Built-in and protected resources retain the catalog's deletion restrictions. This deletes "
    "the resource; remove individual skill files with update_resource instead.",
)
async def delete_resource(
    resource_type: ResourceType,
    resource_id: ResourceId,
    expected_revision: Annotated[int | None, Field(strict=True, ge=1)] = None,
) -> dict[str, JsonValue]:
    definition: dict[str, JsonValue] = {} if expected_revision is None else {"expected_revision": expected_revision}
    return await execute_resource_operation("delete", resource_type, resource_id, definition)
