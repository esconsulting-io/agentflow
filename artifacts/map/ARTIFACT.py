from typing import Any

from framework.artifacts import artifact
from framework.artifacts.inline_visuals import MapContent, summarize_visual


@artifact(
    name="map",
    label="Locations",
    icon="map",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    content_schema=MapContent,
    description="Present named location cards; this does not geocode or fetch map tiles. Saved inline in the conversation; load the assigned spec before authoring.",
    agent=["MainAgent"],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    return summarize_visual("map", content)
