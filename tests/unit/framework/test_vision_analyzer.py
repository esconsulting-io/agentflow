from __future__ import annotations

from types import SimpleNamespace

import pytest

from config.settings import DEFAULT_TOOL_LLM_MODEL
from framework.vision import analyzer as analyzer_module

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.asyncio
async def test_analyze_image_from_bytes_uses_tool_model(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []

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
        image_bytes=b"not-a-real-image-but-good-enough-for-message-assembly",
        prompt="Describe this image.",
        mime_type="image/png",
    )

    assert result == "A receipt for office supplies."
    assert len(calls) == 1
    assert calls[0]["model"] == DEFAULT_TOOL_LLM_MODEL
    assert calls[0]["model_use_case"] == "vision"
    assert calls[0]["require_vision_model"] is True
