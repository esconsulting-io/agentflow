"""Focused contracts for vision model and image utility behavior."""

from unittest.mock import patch

import pytest

from framework.llm.model_registry import get_supported_model_ids, supports_vision
from framework.vision.image_utils import determine_detail_level, get_image_mime_type
from framework.vision.types import DEFAULT_VISION_MODEL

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


def test_default_vision_model_is_the_supported_product_default():
    assert DEFAULT_VISION_MODEL == "openai/gpt-5.4"
    assert supports_vision(DEFAULT_VISION_MODEL)


@pytest.mark.parametrize(
    ("file_name", "expected_mime_type"),
    [
        ("image.jpg", "image/jpeg"),
        ("image.jpeg", "image/jpeg"),
        ("image.png", "image/png"),
        ("image.webp", "image/webp"),
        ("image.gif", "image/gif"),
        ("image.unknown", "image/jpeg"),
    ],
)
def test_get_image_mime_type(file_name, expected_mime_type):
    assert get_image_mime_type(file_name) == expected_mime_type


def test_determine_detail_level_honors_override_and_auto_thresholds():
    assert determine_detail_level("image.jpg", "high") == "high"
    assert determine_detail_level("image.jpg", "low") == "low"

    with (
        patch("framework.vision.image_utils.get_image_size", return_value=(2048, 1536)),
        patch("framework.vision.image_utils.Path.stat") as mock_stat,
    ):
        mock_stat.return_value.st_size = 1_000_000
        assert determine_detail_level("image.jpg", "auto") == "high"

    with (
        patch("framework.vision.image_utils.get_image_size", return_value=(800, 600)),
        patch("framework.vision.image_utils.Path.stat") as mock_stat,
    ):
        mock_stat.return_value.st_size = 800_000
        assert determine_detail_level("image.jpg", "auto") == "low"

        mock_stat.return_value.st_size = 100_000
        assert determine_detail_level("image.jpg", "auto") == "high"
