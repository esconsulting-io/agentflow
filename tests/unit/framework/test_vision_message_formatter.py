"""Exact contracts for vision message formatting."""

from uuid import uuid4

import pytest

from framework.models.enums import FileType
from framework.vision import message_formatter as message_formatter_module
from framework.vision.message_formatter import create_vision_message, is_vision_file
from framework.vision.types import VISION_FILE_TYPES

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


def test_vision_file_types_cover_supported_attachment_images():
    assert {".gif", ".jpeg", ".jpg", ".png", ".webp"} == VISION_FILE_TYPES
    assert FileType.image_types() == frozenset({".jpeg", ".jpg", ".png", ".webp"})

    assert [is_vision_file({"metadata": {"file_type": file_type.upper()}}) for file_type in VISION_FILE_TYPES] == [
        True
    ] * len(VISION_FILE_TYPES)
    assert [
        is_vision_file({"metadata": {"file_type": None}}),
        is_vision_file({"metadata": None}),
        is_vision_file({"metadata": {"file_type": ".pdf"}}),
    ] == [False, False, False]


def test_create_vision_message_formats_url_image_exactly():
    result = create_vision_message(
        "Describe this",
        [{"metadata": {"file_type": ".PNG", "url": "https://example.com/chart.png"}}],
        has_vision_model=True,
    )

    assert result == [
        {"type": "text", "text": "Describe this"},
        {
            "type": "image_url",
            "image_url": {"url": "https://example.com/chart.png", "detail": "low"},
        },
    ]


def test_create_vision_message_formats_local_image_with_mime_and_detail(monkeypatch):
    monkeypatch.setattr(message_formatter_module, "validate_image_file", lambda _file_path: True)
    monkeypatch.setattr(message_formatter_module, "encode_image_to_base64", lambda _file_path: "encoded-image")
    monkeypatch.setattr(message_formatter_module, "determine_detail_level", lambda _file_path, _detail: "high")

    result = create_vision_message(
        "Describe this",
        [{"metadata": {"file_type": ".jpg", "file_path": "/uploads/photo.jpg"}}],
        has_vision_model=True,
    )

    assert result == [
        {"type": "text", "text": "Describe this"},
        {
            "type": "image_url",
            "image_url": {"url": "data:image/jpeg;base64,encoded-image", "detail": "high"},
        },
    ]


def test_create_vision_message_prefers_transient_vision_payload(monkeypatch):
    def _fail_validate(_file_path: str) -> bool:
        raise AssertionError("stale metadata file_path should not be validated")

    monkeypatch.setattr(message_formatter_module, "validate_image_file", _fail_validate)

    result = create_vision_message(
        "Describe this",
        [
            {
                "metadata": {"file_type": ".png", "file_path": "/tmp/deleted-upload.png"},
                "vision_image": {"url": "data:image/png;base64,abc123", "detail": "high"},
            }
        ],
        has_vision_model=True,
        image_detail="low",
    )

    assert result == [
        {"type": "text", "text": "Describe this"},
        {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64,abc123", "detail": "low"},
        },
    ]


def test_create_vision_message_combines_text_and_image_content(monkeypatch):
    file_id = str(uuid4())
    monkeypatch.setattr(message_formatter_module, "validate_image_file", lambda _file_path: True)
    monkeypatch.setattr(message_formatter_module, "encode_image_to_base64", lambda _file_path: "encoded-image")
    monkeypatch.setattr(message_formatter_module, "determine_detail_level", lambda _file_path, _detail: "low")

    result = create_vision_message(
        "Analyze both attachments",
        [
            {
                "content": {"text": "Quarterly revenue increased."},
                "metadata": {"file_id": file_id, "original_name": "report.txt", "file_type": ".txt"},
            },
            {"metadata": {"file_type": ".png", "file_path": "/uploads/chart.png"}},
        ],
        has_vision_model=True,
    )

    assert result == [
        {
            "type": "text",
            "text": (
                "Analyze both attachments\n\n"
                f'<file_document index="1" id="{file_id}" file="report.txt" type="file">'
                "Quarterly revenue increased.</file_document>"
            ),
        },
        {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64,encoded-image", "detail": "low"},
        },
    ]


@pytest.mark.parametrize(
    ("has_vision_model", "file_type"),
    [(False, ".png"), (True, ".txt")],
    ids=["non-vision-model", "no-image-attachment"],
)
def test_create_vision_message_fallback_preserves_text_content(has_vision_model, file_type):
    file_id = str(uuid4())

    result = create_vision_message(
        "Analyze this attachment",
        [
            {
                "content": {"text": "Attachment content"},
                "metadata": {"file_id": file_id, "original_name": f"attachment{file_type}", "file_type": file_type},
            }
        ],
        has_vision_model=has_vision_model,
    )

    assert result == (
        "Analyze this attachment\n\n"
        f'<file_document index="1" id="{file_id}" file="attachment{file_type}" type="file">'
        "Attachment content</file_document>"
    )
