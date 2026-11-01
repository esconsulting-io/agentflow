"""Tool-owned file exports presented through the ordinary artifact reference flow."""

from typing import Any

from artifacts.saved_file.content import SavedFileResult
from framework.artifacts import artifact


@artifact(
    artifact_type="saved_file",
    label="File",
    icon="description",
    default_status="Ready",
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    llm_authored=False,
    content_schema=SavedFileResult,
    description="A saved file the user can download, produced by save_as_file.",
    agent=[],
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """Present a saved file using `<artifact ref="art_xxx" />` with its tool-returned artifact ID.

    The tool owns file creation. Never author a saved_file tag or invent an attachment ID.
    """
    if not content:
        return {"title": "File", "subtitle": None}
    return {"title": content["name"], "subtitle": None}
