"""Focused contracts for vision model and image utility behavior."""

import pytest

from framework.llm.model_registry import (
    get_supported_model_ids,
    supports_vision,
)
from framework.vision.image_utils import ImageMetadata, detail_for_image, get_image_mime_type

pytestmark = [
    pytest.mark.core,
    pytest.mark.critical,
    pytest.mark.mock_only,
    pytest.mark.streaming,
]


def test_model_registry_reports_vision_support():
    assert any(supports_vision(model) for model in get_supported_model_ids())
    assert not supports_vision("openai/gpt-4")
    assert not supports_vision("invalid-model")


@pytest.mark.parametrize(
    ("file_name", "expected_mime_type"),
    [
        ("image.jpg", "image/jpeg"),
        ("image.jpeg", "image/jpeg"),
        ("image.png", "image/png"),
        ("image.webp", "image/webp"),
    ],
)
def test_get_image_mime_type(file_name, expected_mime_type):
    assert get_image_mime_type(file_name) == expected_mime_type


@pytest.mark.parametrize("file_name", ["image.gif", "image.unknown"])
def test_get_image_mime_type_rejects_unsupported_formats(file_name):
    with pytest.raises(ValueError, match="Unsupported image format"):
        get_image_mime_type(file_name)


def test_detail_for_image_uses_size_thresholds():
    large = ImageMetadata(width=2048, height=1536, format="PNG", frame_count=1)
    medium = ImageMetadata(width=800, height=600, format="PNG", frame_count=1)

    assert detail_for_image(large, 1_000_000) == "high"
    assert detail_for_image(medium, 800_000) == "low"
    assert detail_for_image(medium, 100_000) == "high"
