"""Reusable image generation for any agent, independent of its chat transport."""

from typing import Annotated, Any

from pydantic import Field

from framework import ToolRuntimeContext, tool
from framework.attachments import ingest_bytes
from framework.exceptions import ToolError
from framework.observability.usage_context import LLMUsageContext
from framework.services.artifact_service import ArtifactService
from framework.services.image_generation_service import (
    ImageGenerationOptions,
    generate_image as generate_image_bytes,
    resolve_image_generation_model,
)


@tool(
    name="generate_image",
    label="Generate Image",
    description="Generate an image from a detailed visual prompt and return a durable image artifact.",
    group="Agent Capabilities",
    icon="image",
    auth="service",
    supports_async=False,
    cache="never",
    timeout=240,
    required_artifacts=("generated_image",),
)
async def generate_image(
    prompt: Annotated[str, Field(min_length=1, max_length=32000)],
    title: Annotated[str, Field(min_length=1, max_length=140)],
    size: str | None = None,
    quality: str | None = None,
    aspect_ratio: str | None = None,
    background: str | None = None,
    output_format: str = "png",
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Create an image.

    Args:
        prompt: Visual description including the subject, composition, and desired style.
        title: Short image title.
        size: OpenAI supports 1024x1024, 1536x1024, 1024x1536; Gemini supports 1K, 2K, 4K. Omit for default.
        quality: OpenAI quality: low, medium or high. Omit for other providers.
        aspect_ratio: Gemini aspect ratio such as 1:1, 16:9 or 9:16. Omit for OpenAI.
        background: OpenAI background: auto, opaque or transparent. Transparency requires PNG or WebP.
        output_format: png, or jpeg/webp when supported by the configured model.
    """
    identity = runtime.identity
    conversation = runtime.conversation
    if identity.tenant_id is None or identity.user_id is None or identity.agent_id is None:
        raise ToolError("Image generation requires an authenticated agent.", tool_name="generate_image")
    if conversation.conversation_id is None or conversation.message_id is None:
        raise ToolError("Image generation requires a conversation.", tool_name="generate_image")
    if not prompt.strip() or not title.strip():
        raise ToolError("A prompt and title are required.", tool_name="generate_image")
    model = await resolve_image_generation_model(identity.tenant_id, identity.agent_id)
    image = await generate_image_bytes(
        model=model,
        options=ImageGenerationOptions(
            size=size, quality=quality, aspect_ratio=aspect_ratio, background=background, output_format=output_format
        ),
        prompt=prompt,
        tenant_id=identity.tenant_id,
        principal_user_id=identity.user_id,
        usage_context=LLMUsageContext(
            agent_id=identity.agent_id,
            conversation_id=conversation.conversation_id,
            call_id=runtime.execution.call_id,
            parent_call_id=runtime.execution.parent_call_id,
            root_call_id=runtime.execution.root_call_id,
        ),
        usage_event_key=f"image:{runtime.execution.call_id}",
    )
    stored = await ingest_bytes(
        content_bytes=image.data,
        filename=f"generated-image.{image.extension}",
        content_type=image.content_type,
        agent_id=identity.agent_id,
        conversation_id=conversation.conversation_id,
        tenant=identity.tenant_id,
        source="generated_image",
        uploaded_by_user_id=identity.user_id,
    )
    artifact = await ArtifactService.create_artifact(
        conversation_id=conversation.conversation_id,
        artifact_type="generated_image",
        content={
            "title": title,
            "image_file_id": stored["file_id"],
            "filename": stored["name"],
            "content_type": image.content_type,
            "width": image.width,
            "height": image.height,
            "model": image.model,
        },
        created_by_part_id=conversation.message_id,
        state={"stream_status": "complete"},
    )
    return {
        "artifact_ids": [artifact.id],
        "title": title,
        "image_file_id": stored["file_id"],
        "width": image.width,
        "height": image.height,
        "model": image.model,
        "display": f'<artifact ref="{artifact.id}" />',
    }
