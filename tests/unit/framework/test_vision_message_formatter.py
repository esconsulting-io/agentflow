"""Unit coverage for vision message formatting helpers."""

import pytest

from framework.vision.message_formatter import create_vision_message, get_image_count, supports_image_formats

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


def test_get_image_count_normalizes_file_type_metadata():
    file_contents = [
        {"metadata": {"file_type": ".PNG"}},
        {"metadata": {"file_type": None}},
        {"metadata": None},
        {"metadata": {"file_type": ".pdf"}},
    ]

    assert get_image_count(file_contents) == 1


def test_supports_image_formats_normalizes_values():
    assert supports_image_formats([".JPG", ".png"])
    assert not supports_image_formats([".JPG", None])


def test_create_vision_message_uses_shared_file_type_detection():
    result = create_vision_message(
        "Describe this",
        [
            {
                "metadata": {
                    "file_type": ".PNG",
                    "url": "https://example.com/chart.png",
                },
            }
        ],
        has_vision_model=True,
    )

    assert isinstance(result, list)
    assert result[0] == {"type": "text", "text": "Describe this"}
    assert result[1]["type"] == "image_url"
