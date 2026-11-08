from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import summarize_visual
from framework.artifacts.map_content import MapContent


@artifact(
    name="map",
    label="Map",
    icon="map",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=MapContent,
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
