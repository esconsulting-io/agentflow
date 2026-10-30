"""Reusable image generation for any agent, independent of its chat transport."""

from typing import Annotated, Any

from pydantic import Field

from framework import ToolRuntimeContext, tool
from framework.attachments import ingest_bytes
from framework.exceptions import ToolError
from framework.observability.usage_context import LLMUsageContext
from framework.services.artifact_service import ArtifactService
from framework.services.openai_image_service import MAX_IMAGE_BYTES, generate_image as generate_image_bytes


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
)
async def generate_image(
    prompt: Annotated[str, Field(min_length=1, max_length=32000)],
    title: Annotated[str, Field(min_length=1, max_length=140)],
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Create an image.

    Args:
        prompt: Visual description including the subject, composition, and desired style.
        title: Short image title.
    """
    identity = runtime.identity
    conversation = runtime.conversation
    if identity.tenant_id is None or identity.user_id is None or identity.agent_id is None:
        raise ToolError("Image generation requires an authenticated agent.", tool_name="generate_image")
    if conversation.conversation_id is None or conversation.message_id is None:
        raise ToolError("Image generation requires a conversation.", tool_name="generate_image")
    if not prompt.strip() or not title.strip():
        raise ToolError("A prompt and title are required.", tool_name="generate_image")
    image = await generate_image_bytes(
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
        content_bytes=image,
        filename="generated-image.png",
        content_type="image/png",
        agent_id=identity.agent_id,
        conversation_id=conversation.conversation_id,
        tenant=identity.tenant_id,
        source="generated_image",
        uploaded_by_user_id=identity.user_id,
        max_size_bytes=MAX_IMAGE_BYTES,
    )
    artifact = await ArtifactService.create_artifact(
        conversation_id=conversation.conversation_id,
        artifact_type="generated_image",
        content={
            "title": title,
            "image_file_id": stored["file_id"],
            "filename": stored["name"],
            "content_type": "image/png",
        },
        created_by_part_id=conversation.message_id,
        state={"stream_status": "complete"},
    )
    return {"artifact_ids": [artifact.id], "title": title, "image_file_id": stored["file_id"]}
