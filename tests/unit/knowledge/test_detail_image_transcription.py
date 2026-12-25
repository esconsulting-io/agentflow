"""Detail views must reach the provider losslessly, with the original evidence identity."""

import base64
import hashlib
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
from PIL import Image
import pytest

from agentflow_core.document_parsing.image_text_policy import ImageTextExtractionError, PdfDetailRegionImageTextConfig
from agentflow_core.knowledge.sources.image_text import transcribe_document_image
from agentflow_core.utils.service_registry import ServiceRegistry

pytestmark = [pytest.mark.asyncio]


@pytest.mark.parametrize("dimensions", [(1378, 137), (2190, 219), (654, 397)])
async def test_detail_views_preserve_all_source_pixels_in_one_provider_request(monkeypatch, dimensions):
    width, height = dimensions
    pixels = np.zeros((height, width, 3), dtype=np.uint8)
    pixels[:, :, 0] = np.arange(width, dtype=np.uint16) % 256
    pixels[:, :, 1] = np.arange(height, dtype=np.uint16)[:, None] % 256
    pixels[10:20, 40:80] = (17, 29, 43)  # Covered pixels must survive exactly, including their edges.
    buffer = BytesIO()
    Image.fromarray(pixels).save(buffer, "PNG")
    original = buffer.getvalue()
    service = SimpleNamespace(
        create_chat_completion=AsyncMock(
            return_value=SimpleNamespace(
                choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="Visible source text"))]
            )
        )
    )
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_args: service)
    result = await transcribe_document_image(
        original, config=PdfDetailRegionImageTextConfig(model="anthropic/claude-sonnet-4-6"), tenant_id="contoso"
    )
    assert service.create_chat_completion.await_count == 1
    request = service.create_chat_completion.await_args.kwargs
    parts = request["messages"][0]["content"]
    assert [p["type"] for p in parts] == (["image_url"] * (3 if width / height > 4 else 1)) + ["text"]
    decoded = []
    for part in parts[:-1]:
        assert part["image_url"]["detail"] == "high"
        encoded = part["image_url"]["url"].split(",", 1)[1]
        with Image.open(BytesIO(base64.b64decode(encoded))) as image:
            assert image.mode == "RGB"
            decoded.append(np.asarray(image).copy())
    scale = 2 if max(dimensions) < 1568 else 1
    full = decoded[0]
    assert full.shape == (height * scale, width * scale, 3)
    for y in range(scale):
        for x in range(scale):
            assert np.array_equal(full[y::scale, x::scale], pixels)
    if scale == 1:
        assert base64.b64decode(parts[0]["image_url"]["url"].split(",", 1)[1]) == original
    if len(decoded) == 3:
        midpoint = full.shape[1] // 2
        assert np.array_equal(decoded[1], full[:, : midpoint + 64])
        assert np.array_equal(decoded[2], full[:, midpoint - 64 :])
    assert request["model"] == "anthropic/claude-sonnet-4-6" and request["tenant_id"] == "contoso"
    assert request["allow_model_policy_fallback"] is False and request["require_vision_model"] is True
    assert request["request_timeout"] == 60 and request["max_tokens"] == 8192
    assert result.image_sha256 == hashlib.sha256(original).hexdigest()
    assert result.usage_event_key == request["usage_event_key"]


@pytest.mark.parametrize("dimensions", [(3073, 1), (2100, 2000)])
async def test_oversized_detail_input_fails_before_provider_work(monkeypatch, dimensions):
    buffer = BytesIO()
    Image.new("RGB", dimensions).save(buffer, "PNG")
    service = SimpleNamespace(create_chat_completion=AsyncMock())
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_args: service)
    with pytest.raises(ImageTextExtractionError, match="detail processing bounds"):
        await transcribe_document_image(
            buffer.getvalue(),
            config=PdfDetailRegionImageTextConfig(model="anthropic/claude-sonnet-4-6"),
            tenant_id="contoso",
        )
    service.create_chat_completion.assert_not_awaited()
