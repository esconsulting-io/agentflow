"""Unit coverage for vision message formatting helpers."""

import pytest

from framework.vision import message_formatter as message_formatter_module
from framework.vision.message_formatter import create_vision_message, is_vision_file

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


def test_is_vision_file_normalizes_file_type_metadata():
    file_contents = [
        {"metadata": {"file_type": ".PNG"}},
        {"metadata": {"file_type": None}},
        {"metadata": None},
        {"metadata": {"file_type": ".pdf"}},
    ]

    assert [is_vision_file(fc) for fc in file_contents] == [True, False, False, False]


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


def test_create_vision_message_prefers_transient_vision_payload(monkeypatch):
    def _fail_validate(_file_path: str) -> bool:
        raise AssertionError("stale metadata file_path should not be validated")

    monkeypatch.setattr(message_formatter_module, "validate_image_file", _fail_validate)

    result = create_vision_message(
        "Describe this",
        [
            {
                "metadata": {
                    "file_type": ".png",
                    "file_path": "/tmp/deleted-upload.png",
                },
                "vision_image": {
                    "url": "data:image/png;base64,abc123",
                    "detail": "high",
                },
            }
        ],
        has_vision_model=True,
        image_detail="low",
    )

    assert isinstance(result, list)
    assert result[1] == {
        "type": "image_url",
        "image_url": {
            "url": "data:image/png;base64,abc123",
            "detail": "low",
        },
    }
