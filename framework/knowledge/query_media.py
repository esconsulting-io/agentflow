"""Caption-first retrieval query construction.

The KB search runs over a *text* embedding index, so a multimodal user turn
(text + image attachments) has to be reduced to a search string. Dropping the
images loses real query signal — a user who uploads a chart and asks "what does
this show?" gets a search over just "what does this show?".

This module builds the retrieval search text from the visible message plus a
short vision-model caption of each attached image, so the image's content
participates in the vector search ("caption-first" retrieval). It is a strict
improvement over dropping for the existing text-embedding KB; native multimodal
embeddings are the larger future alternative.
"""

from typing import Any

from config.settings import (
    RETRIEVAL_QUERY_CAPTION_MAX_CHARS,
    RETRIEVAL_QUERY_CAPTION_MAX_IMAGES,
)
from framework.llm.model_registry import supports_vision
from framework.logging.enhanced_logger import get_logger
from framework.vision.analyzer import VisionAnalyzer
from framework.vision.message_formatter import is_ready_vision_file

logger = get_logger()


async def _resolve_caption_model(model: str | None) -> str | None:
    """The turn's model when it has vision, else the tenant model waterfall's vision model; None if none."""
    if model and supports_vision(model):
        return model
    from framework.services.tenant_llm_service import TenantModelPolicyError, resolve_task_model

    try:
        return (await resolve_task_model("image captioning for retrieval", require_vision=True)).model
    except TenantModelPolicyError as exc:
        logger.warning(f"No vision-capable model for retrieval captioning: {exc}")
        return None


async def build_retrieval_query_text(
    message: str,
    image_contents: list[dict[str, Any]],
    *,
    model: str | None,
) -> str:
    """Build the KB-search query text from the message and any image attachments.

    Text-only turns return ``message`` unchanged with no vision call. When image
    attachments are present and a vision-capable model is available, up to
    ``RETRIEVAL_QUERY_CAPTION_MAX_IMAGES`` images are captioned in a single
    vision call and the caption is appended as ``[image: <caption>]``. If
    captioning is unavailable or fails, the original text is returned (the prior
    drop behaviour) with a logged warning — retrieval never crashes on this.
    """
    images = [content for content in image_contents if is_ready_vision_file(content)]
    if not images:
        return message

    caption_model = await _resolve_caption_model(model)
    if caption_model is None:
        logger.warning(
            "Caption-first retrieval skipped: no vision-capable model available; "
            f"searching KB with text-only query ({len(images)} image attachment(s) dropped)."
        )
        return message

    capped_images = images[:RETRIEVAL_QUERY_CAPTION_MAX_IMAGES]
    try:
        caption = await VisionAnalyzer().describe_images_for_search(
            capped_images,
            model=caption_model,
            max_chars=RETRIEVAL_QUERY_CAPTION_MAX_CHARS,
        )
    except (ConnectionError, TimeoutError, ValueError, OSError) as e:
        logger.warning(f"Caption-first retrieval failed ({e}); falling back to text-only KB query.")
        return message

    if not caption:
        logger.warning("Caption-first retrieval produced no caption; using text-only KB query.")
        return message

    image_caption_block = f"[image: {caption}]"
    return f"{message}\n\n{image_caption_block}" if message else image_caption_block
