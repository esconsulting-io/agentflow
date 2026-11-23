from copy import deepcopy
from typing import Any

from framework.artifacts import ArtifactViewDefinition, artifact
from framework.artifacts.authored_content import (
    AuthoredArtifactContent,
    inline_rows_dataset,
    validate_dataset_ref,
)
from framework.artifacts.generation_errors import AuthoredArtifactValidationError
from framework.artifacts.inline_visuals import VisualDataset, summarize_visual
from framework.artifacts.json_contract import canonical_json_bytes, json_values_equal
from framework.artifacts.map_content import LayeredMapContent
from framework.artifacts.map_geography import geography_snapshot


async def _prepare_layered_map(
    content: dict[str, Any], previous: dict[str, Any] | None, author: AuthoredArtifactContent
) -> dict[str, Any]:
    """Snapshot each named dataset (unchanged ones keep their saved snapshot) and the registered geography."""
    submitted = content.get("datasets")
    prior = previous.get("datasets", {}) if previous is not None else {}
    if not isinstance(submitted, dict) or not submitted:
        raise AuthoredArtifactValidationError("A layered map needs named datasets")
    await author.resolve_dataset_refs(
        [
            validate_dataset_ref(source["ref"])
            for source in submitted.values()
            if isinstance(source, dict) and set(source) == {"ref"}
        ]
    )
    snapshots = {}
    for name, source in submitted.items():
        if not isinstance(source, dict):
            raise AuthoredArtifactValidationError("A map dataset must be an object")
        if name in prior and json_values_equal(source, prior[name]):
            snapshots[name] = deepcopy(prior[name])
            continue
        if set(source) == {"ref"}:
            snapshot = author.snapshot_resolved_dataset(await author.resolve_dataset_ref(source["ref"]))
        elif set(source) == {"rows"}:
            snapshot = inline_rows_dataset(source["rows"])
        else:
            raise AuthoredArtifactValidationError("Use exactly rows or ref; map snapshots cannot be authored")
        snapshots[name] = VisualDataset.model_validate(snapshot).model_dump(mode="json")
    if "geography_snapshot" in content and (
        previous is None or not json_values_equal(content["geography_snapshot"], previous.get("geography_snapshot"))
    ):
        raise AuthoredArtifactValidationError("geography_snapshot is server-owned")
    boundaries = []
    for layer in content.get("layers", []):
        boundary = layer.get("boundary") if isinstance(layer, dict) else None
        if isinstance(boundary, dict) and boundary.get("kind") != "custom":
            identity = (boundary.get("dataset_id"), boundary.get("version"))
            if any(not isinstance(value, str) or not value for value in identity):
                raise AuthoredArtifactValidationError("Registered boundaries require exact dataset_id/version")
            boundaries.append(identity)
    geography = geography_snapshot(boundaries)
    if previous is not None and isinstance(previous.get("geography_snapshot"), dict):
        prior_geography = previous["geography_snapshot"]
        if json_values_equal(prior_geography.get("datasets"), geography["datasets"]):
            geography = deepcopy(prior_geography)
    return {**content, "datasets": snapshots, "geography_snapshot": geography}


async def _prepare_authored(
    content: dict[str, Any], previous: dict[str, Any] | None, author: AuthoredArtifactContent
) -> dict[str, Any]:
    """Authored maps must contain geography; saved location cards remain readable."""
    if content.get("schema_version") != 2:
        raise AuthoredArtifactValidationError(
            "Maps require schema_version: 2, named datasets and geographic layers. "
            "A location card is not a map. Use registered boundary IDs or supplied coordinates "
            "from the map specification."
        )
    try:
        return await _prepare_layered_map(content, previous, author)
    except ValueError as exc:
        raise AuthoredArtifactValidationError(str(exc)) from exc


def _view_definition(content: dict[str, Any]) -> ArtifactViewDefinition | None:
    """A layered map is one view-controllable map whose whole state a viewer may set."""
    if content.get("schema_version") != 2:
        return None
    return ArtifactViewDefinition(
        definition=canonical_json_bytes(content).decode("utf-8"),
        maps={"map": (content.get("title") or "Map", [])},
        visuals={},
        map_content=content,
    )


@artifact(
    name="map",
    label="Map",
    icon="map",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=LayeredMapContent,
    authored_content_preparer=_prepare_authored,
    view_definition=_view_definition,
    required_skills=("map-geography",),
    description="Display geographic regions, supplied locations, paths and density in a saved interactive map. Load the assigned spec and geography references before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    summary = summarize_visual("map", content)
    if content.get("schema_version") == 2:
        summary["layer_count"] = len(content["layers"])
        summary["dataset_count"] = len(content["datasets"])
        summary["frame_count"] = len(content["frames"])
        summary["layer_kinds"] = list(dict.fromkeys(layer["kind"] for layer in content["layers"]))
    return summary
