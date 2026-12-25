"""Discover and validate view-only component operations against saved artifact definitions."""

import hashlib
from typing import Any

from agentflow_core.artifacts import ArtifactViewDefinition
from agentflow_core.artifacts.artifact_view_service import get_viewer
from agentflow_core.artifacts.custom_renderer import custom_artifact_maps, custom_artifact_visuals
from agentflow_core.artifacts.defaults import get_artifact_default
from agentflow_core.artifacts.inspection import VisualControls
from agentflow_core.artifacts.map_controls import MapControls
from agentflow_core.artifacts.view_models import ViewRegistration, ViewTarget
from agentflow_core.database.base import ArtifactData
from agentflow_core.database.connection import get_database
from agentflow_core.execution.runtime_context import ToolRuntimeContext
from agentflow_core.runtime_resources.artifacts import tool_artifact_spec

VIEW_CONTROLLERS = {"Map": MapControls, "Image": VisualControls, "Chart": VisualControls}


def view_capabilities(targets: list[dict[str, Any]]) -> dict[str, Any]:
    """Expose the same current component capabilities on reads and interaction receipts."""
    components = [
        {key: target[key] for key in ("component_id", "title", "kind", "operations", "current_view")}
        for target in targets
    ]
    result: dict[str, Any] = {"view_components": components}
    if components:
        result["view_operations"] = {
            name: schema.model_json_schema()
            for kind in sorted({item["kind"] for item in components})
            for name, schema in VIEW_CONTROLLERS[kind].operations.items()
        }
    return result


def validate_view_registration(registration: ViewRegistration) -> None:
    """Validate optional client observations at registration, before discovery consumes them."""
    for target in registration.targets:
        controller = VIEW_CONTROLLERS.get(target.kind)
        if controller is None:
            raise ValueError("Unsupported artifact view kind.")
        if target.current_view is not None:
            controller.state_model.model_validate(target.current_view)


async def artifact_view_targets(artifact: ArtifactData, runtime: ToolRuntimeContext) -> list[dict[str, Any]]:
    if not runtime.client.interactive or not runtime.client.artifact_viewer_id:
        return []
    tenant, user = runtime.identity.tenant_id, runtime.identity.user_id
    if not tenant or not user:
        return []
    viewer = await get_viewer(tenant, user, runtime.client.artifact_viewer_id, artifact.conversation_id)
    if viewer is None:
        return []
    spec = await tool_artifact_spec(await get_database(), runtime, artifact.artifact_type)
    if not spec:
        return []
    if spec.mdx_source:
        definition: ArtifactViewDefinition | None = ArtifactViewDefinition(
            definition=spec.mdx_source,
            maps=custom_artifact_maps(spec.mdx_source, artifact.content),
            visuals=custom_artifact_visuals(spec.mdx_source, artifact.content),
        )
    else:
        default = get_artifact_default(artifact.artifact_type)
        definition = (
            default.view_definition(artifact.content)
            if default is not None and default.view_definition is not None
            else None
        )
    if definition is None:
        return []
    maps, visuals, map_content = definition.maps, definition.visuals, definition.map_content
    digest = hashlib.sha256(definition.definition.encode()).hexdigest()
    result = []
    for raw in viewer["targets"]:
        target = ViewTarget.model_validate(raw)
        if target.artifact_id != artifact.id:
            continue
        if target.kind != "Map":
            if target.component_id not in visuals or target.kind != visuals[target.component_id][0]:
                continue
        elif target.component_id not in maps:
            continue
        if (
            artifact.updated_at is None
            or target.definition_hash != digest
            or target.updated_at != artifact.updated_at.isoformat()
        ):
            continue
        if target.kind != "Map":
            result.append(
                {
                    **target.model_dump(mode="json"),
                    "title": visuals[target.component_id][1],
                    "operations": list(VisualControls.operations),
                }
            )
            continue
        title, markers = maps[target.component_id]
        if target.current_view is not None:
            target.current_view = MapControls.state_model.model_validate(target.current_view).model_dump(mode="json")
        result.append(
            {
                **target.model_dump(mode="json"),
                "title": title,
                **({"map_content": map_content} if map_content is not None else {}),
                "point_ids": [point["id"] for point in markers if "id" in point],
                "kind": "Map",
                "operations": [
                    name
                    for name in MapControls.operations
                    if (name != "map.select_point" or any("id" in point for point in markers))
                    and (name != "map.set_state" or map_content is not None)
                ],
            }
        )
    return result
