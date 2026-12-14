"""Caption-first retrieval query construction.

The KB search runs over a *text* embedding index, so a multimodal user turn
(text + image attachments) has to be reduced to a search string. Dropping the
images loses real query signal — a user who uploads a chart and asks "what does
this show?" gets a search over just "what does this show?".

This module builds the retrieval search text from the visible message plus a
short vision-model caption of each attached image, so the image's content
participates in the vector search ("caption-first" retrieval). When no caption
can be made, the search runs on the message text and the result says why, so
the caller can tell the model the images did not take part.
"""

from dataclasses import dataclass
from typing import Any

from config.settings import (
    RETRIEVAL_QUERY_CAPTION_MAX_CHARS,
    RETRIEVAL_QUERY_CAPTION_MAX_IMAGES,
)
from framework.file_inputs.attachment_images import attachment_image_part, resolve_attachment_images
from framework.llm.model_registry import supports_vision
from framework.llm.tenant_model_policy import TenantModelPolicyError
from framework.llm.tenant_resolution import resolve_task_model
from framework.observability.enhanced_logger import get_logger
from framework.security.redaction import exception_log_data
from framework.vision.analyzer import VisionAnalyzer
from framework.vision.file_status import is_ready_vision_file

logger = get_logger()


@dataclass(frozen=True, slots=True)
class RetrievalQueryText:
    """The KB-search text, and why the turn's images are missing from it (None when captioned or imageless)."""

    text: str
    caption_failure: str | None = None


async def _resolve_caption_model(model: str | None) -> str | None:
    """The turn's model when it has vision, else the tenant model waterfall's vision model; None if none."""
    if model and supports_vision(model):
        return model

    try:
        return (await resolve_task_model("image captioning for retrieval", require_vision=True)).model
    except TenantModelPolicyError as exc:
        logger.warning(
            "No vision-capable model for retrieval captioning",
            event="kb.query_media.no_vision_model",
            data=exception_log_data(exc),
        )
        return None


async def build_retrieval_query_text(
    message: str,
    image_contents: list[dict[str, Any]],
    *,
    model: str | None,
) -> RetrievalQueryText:
    """Build the KB-search query text from the message and any image attachments.

    Text-only turns return ``message`` unchanged with no vision call. With image
    attachments, up to ``RETRIEVAL_QUERY_CAPTION_MAX_IMAGES`` images are captioned
    in a single vision call and the caption is appended as ``[image: <caption>]``.
    When no vision model is available, the images cannot be loaded or the caption
    call fails, the text is ``message`` and ``caption_failure`` says why.
    """
    images = [content for content in image_contents if is_ready_vision_file(content)]
    if not images:
        return RetrievalQueryText(message)

    caption_model = await _resolve_caption_model(model)
    if caption_model is None:
        return RetrievalQueryText(message, "no vision-capable model is available")

    refs = [
        attachment_image_part(content["metadata"]["file_id"], content["metadata"]["original_name"], "low")
        for content in images[:RETRIEVAL_QUERY_CAPTION_MAX_IMAGES]
    ]
    [resolved] = await resolve_attachment_images([{"role": "user", "content": refs}], model=caption_model)
    image_parts = [part for part in resolved["content"] if part["type"] == "image_url"]
    if not image_parts:
        return RetrievalQueryText(message, "the images could not be loaded")
    try:
        caption = await VisionAnalyzer().describe_images_for_search(
            image_parts,
            model=caption_model,
            max_chars=RETRIEVAL_QUERY_CAPTION_MAX_CHARS,
        )
    except (ConnectionError, TimeoutError, ValueError, OSError, RuntimeError) as exc:
        logger.warning(
            "Caption-first retrieval failed; searching with the message text only",
            event="retrieval.caption_failed",
            exc_info=True,
        )
        return RetrievalQueryText(message, f"the caption call failed ({type(exc).__name__})")

    if not caption:
        return RetrievalQueryText(message, "the caption call returned no text")

    image_caption_block = f"[image: {caption}]"
    return RetrievalQueryText(f"{message}\n\n{image_caption_block}" if message else image_caption_block)
