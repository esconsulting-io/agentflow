"""A generated image backed by the normal attachment store."""

from typing import Any

from pydantic import BaseModel

from framework.artifacts import artifact


class GeneratedImageContent(BaseModel):
    title: str
    image_file_id: str
    filename: str
    content_type: str = "image/png"


@artifact(
    artifact_type="generated_image",
    label="Generated Image",
    icon="image",
    content_schema=GeneratedImageContent,
    supports_streaming=False,
    display_mode="inline",
    auto_open="never",
    llm_authored=False,
    server_managed_content_keys=("image_file_id", "filename", "content_type"),
    description="An image created with generate_image and stored as a conversation attachment.",
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    """Generated image: use generate_image to create one; never author image artifact XML."""
    if not content:
        return {"title": "Generated image", "subtitle": "Generated image", "content_preview": ""}
    return {"title": content["title"], "subtitle": "Generated image", "content_preview": content["filename"]}
