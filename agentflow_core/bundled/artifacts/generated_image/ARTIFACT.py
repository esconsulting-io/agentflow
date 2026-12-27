"""A generated image backed by the normal attachment store."""

from typing import Any

from pydantic import BaseModel

from agentflow_core.artifacts import artifact


class GeneratedImageContent(BaseModel):
    title: str
    image_file_id: str
    filename: str
    content_type: str = "image/png"
    width: int
    height: int
    model: str


@artifact(
    required_tools=("generate_image",),
    name="generated_image",
    label="Generated Image",
    icon="image",
    default_status="Ready",
    in_progress_status="Generating",
    content_schema=GeneratedImageContent,
    supports_streaming=False,
    display_mode="inline",
    llm_authored=False,
    server_managed_content_keys=("image_file_id", "filename", "content_type", "width", "height", "model"),
    description="An image created with generate_image and stored as a conversation attachment.",
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """Generated image: use generate_image to create one; never author image artifact XML.

    Present an existing image with <artifact ref="art_ID" /> using its exact returned ID.
    Reuse that reference in later turns without generating again. Arrange multiple images with
    <gallery><artifact ref="art_FIRST" /><artifact ref="art_SECOND" /></gallery>, or the existing
    carousel/split layouts. The image_file_id is a normal attachment reference usable by other
    artifacts that accept image_file_id or file_id. Do not invent a public URL or regenerate to display."""
    if not content:
        return {"title": "Generated image", "subtitle": "Generated image", "content_preview": ""}
    return {"title": content["title"], "subtitle": "Generated image", "content_preview": content.get("filename", "")}
