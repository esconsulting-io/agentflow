"""Discover and validate view-only component operations against saved artifact definitions."""

import hashlib
from typing import Any

from framework.artifacts import list_artifacts
from framework.artifacts.custom_renderer import custom_artifact_maps
from framework.artifacts.map_controls import MapControls
from framework.artifacts.view_models import ViewRegistration, ViewTarget
from framework.database.base import ArtifactData
from framework.database.connection import get_database
from framework.prompts.catalog_block import filter_runtime_resource_catalog
from framework.services.artifact_view_service import get_viewer
from framework.tools.runtime_context import ToolRuntimeContext

VIEW_CONTROLLERS = {"Map": MapControls}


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
    catalog = filter_runtime_resource_catalog(
        await list_artifacts(
            db=await get_database(),
            agent_id=runtime.identity.agent_id,
            scope=list(runtime.resources.artifacts) if runtime.resources.artifacts is not None else None,
        ),
        resource_type="artifact_type",
    )
    spec = next((item for item in catalog if item.name == artifact.artifact_type), None)
    if not spec or not spec.mdx_source:
        return []
    maps = custom_artifact_maps(spec.mdx_source, artifact.content)
    digest = hashlib.sha256(spec.mdx_source.encode()).hexdigest()
    result = []
    for raw in viewer["targets"]:
        target = ViewTarget.model_validate(raw)
        if target.artifact_id != artifact.id or target.kind != "Map" or target.component_id not in maps:
            continue
        if (
            artifact.updated_at is None
            or target.definition_hash != digest
            or target.updated_at != artifact.updated_at.isoformat()
        ):
            continue
        title, markers = maps[target.component_id]
        if target.current_view is not None:
            target.current_view = MapControls.state_model.model_validate(target.current_view).model_dump(mode="json")
        result.append(
            {
                **target.model_dump(mode="json"),
                "title": title,
                "point_ids": [point["id"] for point in markers if "id" in point],
                "kind": "Map",
                "operations": [
                    name
                    for name in MapControls.operations
                    if name != "map.select_point" or any("id" in point for point in markers)
                ],
            }
        )
    return result
