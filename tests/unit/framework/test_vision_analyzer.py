from __future__ import annotations

import base64
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image
import pytest

from config.settings import DEFAULT_TOOL_LLM_MODEL
from framework.vision import analyzer as analyzer_module

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.asyncio
async def test_analyze_image_from_bytes_uses_tool_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """A successful image analysis must actually send the original pixels."""
    calls: list[dict] = []
    image = BytesIO()
    Image.new("RGB", (4, 3), color="red").save(image, format="PNG")
    image_bytes = image.getvalue()

    class FakeLLMService:
        async def create_chat_completion(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(message=SimpleNamespace(content="A receipt for office supplies.")),
                ]
            )

    monkeypatch.setattr(analyzer_module.ServiceRegistry, "get", lambda _name: FakeLLMService())

    result = await analyzer_module.VisionAnalyzer().analyze_image_from_bytes(
        image_bytes=image_bytes,
        prompt="Describe this image.",
        mime_type="image/png",
    )

    assert result == "A receipt for office supplies."
    assert len(calls) == 1
    assert calls[0]["model"] == DEFAULT_TOOL_LLM_MODEL
    assert "model_" + "use_case" not in calls[0]
    assert calls[0]["require_vision_model"] is True
    assert calls[0]["stream"] is False
    assert "max_tokens" not in calls[0]
    assert calls[0]["messages"] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Describe this image."},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/png;base64,{base64.b64encode(image_bytes).decode()}",
                        "detail": "high",
                    },
                },
            ],
        }
    ]


@pytest.mark.asyncio
async def test_analyze_image_rejects_text_only_formatter_output(monkeypatch: pytest.MonkeyPatch) -> None:
    completion = AsyncMock(
        return_value=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="A false description."))])
    )
    monkeypatch.setattr(
        analyzer_module.ServiceRegistry, "get", lambda _name: SimpleNamespace(create_chat_completion=completion)
    )
    monkeypatch.setattr(analyzer_module, "create_vision_message", lambda **_kwargs: [{"type": "text", "text": "image"}])

    result = await analyzer_module.VisionAnalyzer().analyze_image_from_bytes(b"unused", "Describe this image.")

    assert result == "Vision analysis failed: Vision image content is unavailable."
    completion.assert_not_awaited()
