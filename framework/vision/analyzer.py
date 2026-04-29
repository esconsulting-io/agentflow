"""
A centralized service for analyzing images with vision-capable LLMs.
"""

import base64
import mimetypes

from config.settings import DEFAULT_AGENT_LLM_MODEL
from framework.context.tool_context import get_tenant_id
from framework.logging.enhanced_logger import get_logger
from framework.services.service_registry import ServiceRegistry
from framework.vision.message_formatter import create_vision_message

logger = get_logger()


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

    async def analyze_image_from_path(self, file_path: str, prompt: str, detail_level: str = "high") -> str:
        """
        Analyzes an image from a file path using a vision-capable LLM.
        """
        try:
            with open(file_path, "rb") as f:
                image_bytes = f.read()

            mime_type, _ = mimetypes.guess_type(file_path)
            if not mime_type or not mime_type.startswith("image/"):
                mime_type = "image/png"  # Fallback

            return await self.analyze_image_from_bytes(
                image_bytes=image_bytes,
                prompt=prompt,
                mime_type=mime_type,
                detail_level=detail_level,
            )
        except FileNotFoundError:
            logger.error(f"Vision analysis failed: File not found at {file_path}")
            return "Vision analysis failed: File not found."
        except (ConnectionError, TimeoutError, ValueError, OSError) as e:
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
                "content": img_base64,
                "metadata": {
                    "file_type": f".{mime_type.split('/')[-1]}",
                    "source": "vision_analyzer",
                },
            }

            vision_message_content = create_vision_message(
                text=prompt,
                file_contents=[file_content],
                has_vision_model=True,
                image_detail=detail_level,
            )

            response = await self.llm_service.create_chat_completion(
                messages=[{"role": "user", "content": vision_message_content}],
                model=DEFAULT_AGENT_LLM_MODEL,
                temperature=0.1,
                stream=False,
                tenant_id=get_tenant_id(),
                model_use_case="vision",
                require_vision_model=True,
            )

            if response.choices and response.choices[0].message.content:
                return response.choices[0].message.content.strip()
            else:
                return "Vision analysis failed: No content in response."

        except (ConnectionError, TimeoutError, ValueError, OSError) as e:
            logger.error(f"Error during vision analysis: {e}")
            return f"Vision analysis failed: {e}"
