"""Send a view-only command and report its observed client outcome."""

import asyncio
from collections.abc import AsyncIterator
from typing import Annotated, Any

from pydantic import Field, JsonValue

from agentflow_core import ToolRuntimeContext, tool
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.artifact_view_service import (
    create_view_request,
    discard_view_request,
    wait_view_response,
)
from agentflow_core.artifacts.inspection import INSPECT_OPERATION
from agentflow_core.artifacts.view_models import ViewTarget
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.exceptions import ToolError
from agentflow_core.runtime_resources.view_controls import VIEW_CONTROLLERS, artifact_view_targets, view_capabilities


@tool(
    label="Interact with Artifact",
    description=(
        "Control an existing open artifact view without editing saved content. First read_artifact to discover its "
        "view_components and exact supported operations/argument schemas. Target one component_id. "
        "Pass arguments matching the discovered operation schema. Successful interactions return current "
        "view_components and operation schemas, including newly opened content. Use them to finish the user's "
        "requested inspections in the same turn. "
        "Run operations on the same component sequentially. Wait for requested view changes to be applied before "
        "inspecting their result; a capture from before the last change is not verification of that change. "
        "artifact.inspect requests original image pixels or a current-view export for maps and charts. "
        "The returned image is delivered to your vision context; inspect only when visual evidence is needed. "
        "Returns applied only after the originating viewer reports its "
        "observed result. Unavailable, failed and superseded are not success. "
        "Never claim the view moved without applied. "
        "This does not open a closed artifact or modify its data. "
        "When unavailable, do not emit an artifact reference unless the user asks to reopen it. "
        "Describe the visible result briefly; omit internal IDs and numerical diagnostics unless requested."
    ),
    tags=["artifact"],
    group="Agent Capabilities",
    icon="ui-card",
    auth=None,
    supports_async=False,
    cache="never",
)
async def interact_artifact(
    artifact_id: Annotated[
        str,
        Field(pattern=r"^art_[A-Za-z0-9_-]{1,128}$", description="Exact art_ id of an artifact in this conversation."),
    ],
    component_id: Annotated[
        str,
        Field(
            min_length=1, max_length=128, description="component_id of one entry in read_artifact's view_components."
        ),
    ],
    operation: Annotated[
        str,
        Field(
            min_length=1,
            max_length=100,
            description="One operation name listed for that component, e.g. artifact.inspect.",
        ),
    ],
    arguments: Annotated[
        dict[str, JsonValue],
        Field(description="Arguments matching that operation's listed schema; {} when it takes none."),
    ],
    *,
    runtime: ToolRuntimeContext,
) -> AsyncIterator[dict[str, Any]]:
    conversation = runtime.conversation.conversation_id
    user, tenant = runtime.identity.user_id, runtime.identity.tenant_id
    if not conversation or not user or not tenant:
        raise ToolError("View control requires an authenticated conversation.", tool_name="interact_artifact")
    db = await get_database()
    if not await ConversationGrantStore(db).verify_conversation_access(
        conversation, user, required_access_level="editor"
    ):
        raise ToolError("View control requires conversation access.", tool_name="interact_artifact")
    artifact = await ArtifactService.get_artifact(artifact_id)
    if artifact is None or artifact.conversation_id != conversation:
        raise ToolError("Artifact not found in this conversation.", tool_name="interact_artifact")
    targets = await artifact_view_targets(artifact, runtime)
    target = next((item for item in targets if item["component_id"] == component_id), None)
    if target is None:
        yield {"status": "unavailable", "artifact_id": artifact_id, "component_id": component_id}
        return
    if operation not in target["operations"]:
        raise ToolError(
            "Unsupported view operation. Read the artifact's supported view operations.", tool_name="interact_artifact"
        )
    controller = VIEW_CONTROLLERS[target["kind"]]
    try:
        validated = controller.arguments(operation, arguments, target)
    except ValueError as exc:
        raise ToolError(f"Invalid view arguments: {exc}", tool_name="interact_artifact") from exc
    target_identity = ViewTarget.model_validate({key: target[key] for key in ViewTarget.model_fields})
    if runtime.client.artifact_viewer_id is None:
        raise ToolError("Artifact view control requires an active viewer.", tool_name="interact_artifact")
    request = await create_view_request(
        tenant, runtime.client.artifact_viewer_id, conversation, target_identity, operation, validated
    )
    response_task = asyncio.create_task(wait_view_response(tenant, request["command_id"]))
    cancellation = (
        asyncio.create_task(runtime.cancellation_token.wait()) if runtime.cancellation_token is not None else None
    )
    try:
        yield dict(request)
        if cancellation is not None:
            done, _ = await asyncio.wait([response_task, cancellation], return_when=asyncio.FIRST_COMPLETED)
            if cancellation in done:
                raise asyncio.CancelledError
        result = await response_task
        if result.status == "applied":
            try:
                result.observed = controller.observed(operation, validated, result.observed)
            except ValueError as exc:
                raise ToolError("Viewer reported an invalid observed result.", tool_name="interact_artifact") from exc
        output = {"artifact_id": artifact_id, "component_id": component_id, **result.model_dump(mode="json")}
        if result.status == "applied" and operation != INSPECT_OPERATION:
            output.update(view_capabilities(await artifact_view_targets(artifact, runtime)))
        if operation == INSPECT_OPERATION and result.status == "applied":
            output.update(
                type="tool_images",
                images=[{"file_id": result.observed["file_id"], "caption": result.observed["caption"]}],
            )
        yield output
    finally:
        response_task.cancel()
        if cancellation is not None:
            cancellation.cancel()
        await asyncio.gather(response_task, *([cancellation] if cancellation else []), return_exceptions=True)
        await discard_view_request(tenant, request["command_id"])
