"""
A centralized service for analyzing images with vision-capable LLMs.
"""

import asyncio
import base64
from pathlib import Path
from typing import Any

from agentflow_core.budget.contributed_context import resolve_budget_context
from agentflow_core.context.tool_context import get_auth_principal, get_tenant_id
from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.document_parsing.image_reader import get_image_mime_type
from agentflow_core.identity.plugin_adapter import to_plugin_auth_principal
from agentflow_core.llm import tenant_resolution
from agentflow_core.llm.reasoning import background_reasoning_for_model
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.usage_context import SYSTEM_USAGE_AGENT_NAME
from agentflow_core.plugins.budget_context import BudgetContext, get_current_budget_context
from agentflow_core.utils.service_registry import ServiceRegistry
from agentflow_core.vision.message_formatter import create_vision_message

logger = get_logger()

VISION_COMPLETION_MAX_TOKENS = 16384


class VisionAnalysisError(Exception):
    """The vision provider produced no description of an image."""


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
            principal.is_runtime_session
            or principal.is_internal_proxy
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
            max_tokens=VISION_COMPLETION_MAX_TOKENS,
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
        """Describe the image at ``file_path`` with a vision-capable LLM; raise ``VisionAnalysisError`` on failure."""
        try:
            image_bytes = await asyncio.to_thread(Path(file_path).read_bytes)
            mime_type = get_image_mime_type(file_path)
        except (ValueError, OSError) as e:
            raise VisionAnalysisError("Could not read the image file for vision analysis") from e

        return await self.analyze_image_from_bytes(
            image_bytes=image_bytes,
            prompt=prompt,
            mime_type=mime_type,
            detail_level=detail_level,
        )

    async def analyze_image_from_bytes(
        self,
        image_bytes: bytes,
        prompt: str,
        mime_type: str = "image/png",
        detail_level: str = "high",
    ) -> str:
        """Describe image bytes with a vision-capable LLM; raise ``VisionAnalysisError`` when no description results."""
        if not self.llm_service:
            raise VisionAnalysisError("LLM service is not configured")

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

            usage_context = await _image_usage_context()
            resolved = await tenant_resolution.resolve_task_model("image analysis", require_vision=True)
            content = await self._complete(vision_message_content, model=resolved.model, context=usage_context)
        except (ValueError, OSError) as e:
            raise VisionAnalysisError(f"Vision analysis failed: {e}") from e
        if content is None:
            raise VisionAnalysisError("Vision response had no content")
        return content
