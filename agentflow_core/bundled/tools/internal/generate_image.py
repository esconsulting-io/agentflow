"""Reusable image generation for any agent, independent of its chat transport."""

from collections.abc import AsyncIterator
from typing import Annotated, Any, Literal

from pydantic import Field

from agentflow_core import ToolRuntimeContext, tool
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.progress import artifact_result_delta_payload
from agentflow_core.artifacts.writer import new_artifact_id
from agentflow_core.attachments import ingest_bytes
from agentflow_core.cancellation import OperationCancelled
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.exceptions import ToolError
from agentflow_core.llm.image_generation import ImageGenerationError, ImageModelUnavailableError
from agentflow_core.llm.model_registry import ImageGenerationModelId
from agentflow_core.tools.argument_locks import ModelArgumentUnavailableError
from agentflow_core.tools.image_generation_service import (
    ImageGenerationOptions,
    generate_image as generate_image_bytes,
    resolve_image_generation_model,
)


@tool(
    name="generate_image",
    label="Generate Image",
    description=(
        "Generate one new image from a text prompt with the workspace's image model, or the image model given in "
        "model, and save it as a generated_image artifact. Returns {artifact_ids, title, image_file_id, width, "
        'height, model, display}; show it with the returned <artifact ref="art_xxx" /> marker. Each call is a '
        "paid generation: write the full prompt once instead of iterating. Use native artifact XML for "
        "data visualizations. Option values a model does not support are rejected with the list "
        "of supported values: OpenAI models take size, quality and background; Gemini models take size and "
        "aspect_ratio."
    ),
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
    size: Literal["1024x1024", "1536x1024", "1024x1536", "1K", "2K", "4K"] | None = None,
    quality: Literal["low", "medium", "high", "xhigh", "max"] | None = None,
    aspect_ratio: Literal["1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9"] | None = None,
    background: Literal["auto", "opaque", "transparent"] | None = None,
    output_format: Literal["png", "jpeg", "webp"] = "png",
    model: ImageGenerationModelId | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> AsyncIterator[dict[str, Any]]:
    """Create an image.

    Args:
        prompt: Visual description including the subject, composition, and desired style.
        title: Short image title.
        size: OpenAI supports 1024x1024, 1536x1024, 1024x1536; Gemini supports 1K, 2K, 4K. Omit for default.
        quality: OpenAI quality: low, medium, high, xhigh or max. Omit for other providers.
        aspect_ratio: Gemini aspect ratio. Omit for OpenAI.
        background: OpenAI background: auto, opaque or transparent. Transparency requires PNG or WebP.
        output_format: png, or jpeg/webp when the model supports them (OpenAI).
        model: Image-generation model id; list_models(kind="image_generation") lists the ones you can use. Omit
            unless the user asked for a specific model.
    """
    identity = runtime.identity
    conversation = runtime.conversation
    if identity.tenant_id is None or identity.user_id is None or identity.agent_id is None:
        raise ToolError("Image generation requires an authenticated agent.", tool_name="generate_image")
    if conversation.conversation_id is None or conversation.message_id is None:
        raise ToolError("Image generation requires a conversation.", tool_name="generate_image")
    if not prompt.strip() or not title.strip():
        raise ToolError("A prompt and title are required.", tool_name="generate_image")
    try:
        image_model = await resolve_image_generation_model(identity.tenant_id, model)
    except ImageGenerationError as error:
        # The framework fills an unset model with the workspace default image model before the tool runs, so
        # ``model`` is unset only when that default is unset or unavailable; that error is the tool's own failure.
        if model is None:
            raise ToolError(str(error), tool_name="generate_image", is_retryable=False) from error
        raise ModelArgumentUnavailableError(
            tool_name="generate_image",
            argument="model",
            model=model,
            purpose="generate this image",
            reason=str(error),
            alternatives=None,
        ) from error
    ratio = aspect_ratio or {"1536x1024": "3:2", "1024x1536": "2:3"}.get(size or "", "1:1")
    # Reserve the presentation ID without persisting a broken attachment if the provider refuses the call.
    artifact_id = new_artifact_id()
    conversation_id = conversation.conversation_id

    def preview(status: str) -> dict[str, Any]:
        return artifact_result_delta_payload(
            artifact_id=artifact_id,
            artifact_type="generated_image",
            conversation_id=conversation_id,
            content={"title": title, "aspect_ratio": ratio},
            state={"stream_status": status},
        )

    yield preview("executing")
    try:
        try:
            image = await generate_image_bytes(
                model=image_model,
                options=ImageGenerationOptions(
                    size=size,
                    quality=quality,
                    aspect_ratio=aspect_ratio,
                    background=background,
                    output_format=output_format,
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
        except ImageModelUnavailableError as error:
            raise ModelArgumentUnavailableError(
                tool_name="generate_image",
                argument="model",
                model=image_model,
                purpose="generate this image",
                reason=str(error),
                alternatives=None,
            ) from error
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
            artifact_id=artifact_id,
            conversation_id=conversation_id,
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
    except OperationCancelled:
        yield preview("cancelled")
        raise
    except Exception:
        yield preview("error")
        raise

    yield artifact_result_delta_payload(
        artifact=artifact,
        artifact_id=artifact.id,
        artifact_type="generated_image",
        conversation_id=conversation_id,
        content=artifact.content,
    )
    yield {
        "artifact_ids": [artifact.id],
        "title": title,
        "image_file_id": stored["file_id"],
        "width": image.width,
        "height": image.height,
        "model": image.model,
        "display": f'<artifact ref="{artifact.id}" />',
    }
