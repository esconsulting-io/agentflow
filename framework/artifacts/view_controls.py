"""Discover and validate view-only component operations against saved artifact definitions."""

import hashlib
from typing import Any

from framework.artifacts import list_artifacts
from framework.artifacts.custom_renderer import custom_artifact_maps, custom_artifact_visuals
from framework.artifacts.inspection import VisualControls
from framework.artifacts.json_contract import canonical_json_bytes
from framework.artifacts.map_controls import MapControls
from framework.artifacts.view_models import ViewRegistration, ViewTarget
from framework.database.base import ArtifactData
from framework.database.connection import get_database
from framework.prompts.catalog_block import filter_runtime_resource_catalog
from framework.services.artifact_view_service import get_viewer
from framework.services.markdown_render import render_markdown_to_html
from framework.tools.runtime_context import ToolRuntimeContext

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
    catalog = filter_runtime_resource_catalog(
        await list_artifacts(
            db=await get_database(),
            agent_id=runtime.identity.agent_id,
            scope=list(runtime.resources.artifacts) if runtime.resources.artifacts is not None else None,
        ),
        resource_type="artifact_type",
    )
    spec = next((item for item in catalog if item.name == artifact.artifact_type), None)
    if not spec:
        return []
    maps = {}
    visuals = {}
    proper_map = artifact.artifact_type == "map" and artifact.content.get("schema_version") == 2
    if spec.mdx_source:
        source = spec.mdx_source
        maps = custom_artifact_maps(source, artifact.content)
        visuals = custom_artifact_visuals(source, artifact.content)
    elif proper_map:
        source = canonical_json_bytes(artifact.content).decode("utf-8")
        maps = {"map": (artifact.content.get("title") or "Map", [])}
    elif artifact.artifact_type == "report":
        source = artifact.content["content"]
        charts, _html = render_markdown_to_html(source)
        visuals = {
            f"chart-{index}": ("Chart", chart.get("title") or f"Chart {index + 1}")
            for index, chart in enumerate(chart for chart in charts if chart is not None)
        }
    else:
        return []
    digest = hashlib.sha256(source.encode()).hexdigest()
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
                **({"map_content": artifact.content} if proper_map else {}),
                "point_ids": [point["id"] for point in markers if "id" in point],
                "kind": "Map",
                "operations": [
                    name
                    for name in MapControls.operations
                    if (name != "map.select_point" or any("id" in point for point in markers))
                    and (name != "map.set_state" or proper_map)
                ],
            }
        )
    return result
