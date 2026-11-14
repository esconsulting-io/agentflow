"""
A centralized service for analyzing images with vision-capable LLMs.
"""

import base64
from typing import Any

from framework.budget.context import BudgetContext, get_current_budget_context
from framework.budget.contributed_context import resolve_budget_context
from framework.context.tool_context import get_auth_principal, get_tenant_id
from framework.execution.runtime_session_tokens import RUNTIME_SESSION_TOKEN_USE
from framework.llm.model_registry import background_reasoning_for_model
from framework.logging.enhanced_logger import get_logger
from framework.observability.usage_context import SYSTEM_USAGE_AGENT_NAME, LLMUsageContext
from framework.plugins.principal_adapter import to_plugin_auth_principal
from framework.services.service_registry import ServiceRegistry
from framework.vision.image_utils import get_image_mime_type
from framework.vision.message_formatter import create_vision_message, is_ready_vision_file

logger = get_logger()

# Asks for a short, embedding-friendly description rather than an essay so the
# caption can be folded into a KB-search query without diluting the text signal.
_SEARCH_CAPTION_PROMPT = (
    "Describe the attached image(s) for a knowledge-base search. "
    "Write one concise sentence per image naming the key visible subjects, objects, "
    "text, and any chart/diagram content. Be factual and terse — no preamble, no markdown."
)


async def _image_usage_context() -> LLMUsageContext:
    """Resolve ordinary library image spend without replacing trusted operation funding."""
    principal = get_auth_principal()
    tenant = get_tenant_id()
    if principal is None or tenant is None or principal.tenant_name != tenant:
        raise RuntimeError("Image analysis requires trusted tenant funding.")

    context = get_current_budget_context()
    if context is not None and not isinstance(context, BudgetContext):
        raise RuntimeError("Image analysis requires trusted tenant funding.")
    if context is None:
        if (
            principal.token_use in {RUNTIME_SESSION_TOKEN_USE, "internal_proxy"}
            or principal.runtime_provider is not None
            or principal.runtime_scope_path
        ):
            context = principal.runtime_budget_context
            if not isinstance(context, BudgetContext):
                raise RuntimeError("Image analysis requires trusted tenant funding.")
        else:
            try:
                context = await resolve_budget_context(
                    principal=to_plugin_auth_principal(principal), tenant_name=tenant, scope_path=None
                )
            except (TypeError, ValueError, ConnectionError, TimeoutError, OSError) as exc:
                # These failures must reach ingestion's unavailable-original contract,
                # not the image parser's optional metadata-only fallback.
                raise RuntimeError("Image analysis funding is unavailable.") from exc
    return LLMUsageContext(agent_name=SYSTEM_USAGE_AGENT_NAME, budget_context=context)


class VisionAnalyzer:
    """A centralized service for analyzing images with vision models."""

    def __init__(self):
        # Try to get the LLM service, but handle the case where it's not available
        try:
            self.llm_service = ServiceRegistry.get("llm_service")
        except ValueError:
            # LLM service not available (e.g., during testing or before full app startup)
            self.llm_service = None
            logger.debug("LLM service not available in VisionAnalyzer - vision analysis will be skipped")

    async def _complete(
        self, content: str | list[dict[str, Any]], *, model: str, context: LLMUsageContext
    ) -> str | None:
        """Run one vision completion; return its stripped text, or None when the response has none."""
        if self.llm_service is None:
            raise RuntimeError("Vision completion requires the LLM service.")
        response = await self.llm_service.create_chat_completion(
            messages=[{"role": "user", "content": content}],
            model=model,
            stream=False,
            # Pin background reasoning explicitly: this helper must never inherit a
            # chat-path reasoning default, whose change would silently move its
            # cost and latency budget.
            reasoning=background_reasoning_for_model(model),
            tenant_id=get_tenant_id(),
            require_vision_model=True,
            context=context,
        )
        if not (response.choices and response.choices[0].message.content):
            return None
        return response.choices[0].message.content.strip()

    async def analyze_image_from_path(self, file_path: str, prompt: str, detail_level: str = "high") -> str:
        """
        Analyzes an image from a file path using a vision-capable LLM.
        """
        try:
            with open(file_path, "rb") as f:
                image_bytes = f.read()

            return await self.analyze_image_from_bytes(
                image_bytes=image_bytes,
                prompt=prompt,
                mime_type=get_image_mime_type(file_path),
                detail_level=detail_level,
            )
        except FileNotFoundError:
            logger.error(f"Vision analysis failed: File not found at {file_path}")
            return "Vision analysis failed: File not found."
        except (ValueError, OSError) as e:
            logger.error(f"Error reading image file for vision analysis: {e}")
            return "Vision analysis failed: Could not read image file."

    async def analyze_image_from_bytes(
        self,
        image_bytes: bytes,
        prompt: str,
        mime_type: str = "image/png",
        detail_level: str = "high",
    ) -> str:
        """
        Analyzes an image from byte data using a vision-capable LLM.
        """
        if not self.llm_service:
            logger.debug("LLM service not available for vision analysis.")
            return "Vision analysis unavailable: LLM service not configured."

        try:
            img_base64 = base64.b64encode(image_bytes).decode("utf-8")

            file_content = {
                "vision_image": {"url": f"data:{mime_type};base64,{img_base64}"},
                "metadata": {
                    "file_type": f".{mime_type.split('/')[-1]}",
                    "source": "vision_analyzer",
                },
            }

            vision_message_content = create_vision_message(
                text=prompt,
                file_contents=[file_content],
                image_detail=detail_level,
            )
            if not isinstance(vision_message_content, list) or not any(
                part.get("type") == "image_url" for part in vision_message_content
            ):
                raise ValueError("Vision image content is unavailable.")

            from framework.services.tenant_llm_service import resolve_task_model

            usage_context = await _image_usage_context()
            resolved = await resolve_task_model("image analysis", require_vision=True)
            content = await self._complete(vision_message_content, model=resolved.model, context=usage_context)
            if content is None:
                return "Vision analysis failed: No content in response."
            return content

        except (ValueError, OSError) as e:
            logger.error(f"Error during vision analysis: {e}")
            return f"Vision analysis failed: {e}"

    async def describe_images_for_search(
        self,
        image_contents: list[dict[str, Any]],
        *,
        model: str,
        max_chars: int,
    ) -> str | None:
        """Caption a batch of image attachments for a KB-search query.

        ``image_contents`` are attachment payload dicts (the shape produced by
        ``gather_attachment_contents``); non-image entries are ignored. Returns a
        concise text description of the images in a single vision call, or
        ``None`` when no usable image content or LLM service is available so the
        caller can fall back to text-only search. Raises on a genuine vision call
        failure so the caller can log and degrade rather than silently swallow.
        """
        if not self.llm_service:
            logger.debug("LLM service not available for image captioning.")
            return None

        images = [content for content in image_contents if is_ready_vision_file(content)]
        if not images:
            return None

        vision_message_content = create_vision_message(
            text=_SEARCH_CAPTION_PROMPT,
            file_contents=images,
            image_detail="low",
        )

        content = await self._complete(
            vision_message_content, model=model, context=LLMUsageContext(agent_name=SYSTEM_USAGE_AGENT_NAME)
        )
        if not content:
            return None
        return content[:max_chars].rstrip()
