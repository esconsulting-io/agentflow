"""Exact contracts for vision message formatting."""

from uuid import uuid4

import pytest

from framework.models.enums import FileType
from framework.vision import message_formatter as message_formatter_module
from framework.vision.message_formatter import create_vision_message, is_ready_vision_file, is_vision_file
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


def test_unavailable_image_is_not_sent_to_vision_model():
    content = {
        "metadata": {
            "file_type": ".png",
            "processing_status": "unavailable",
            "processing_error": "Image is too large for vision processing.",
        }
    }

    assert is_ready_vision_file(content) is False
    assert create_vision_message("Describe this", [content], has_vision_model=True) == (
        'Describe this\n\n<file_document index="1" id="unknown" file="unknown" type="file" '
        'status="unavailable">Image is too large for vision processing.</file_document>'
    )

    assert is_ready_vision_file({"metadata": {"file_type": ".png", "processing": True}}) is False


def test_legacy_file_formatter_escapes_attachment_markup():
    result = create_vision_message(
        "Review this",
        [
            {
                "metadata": {
                    "file_id": 'id" onmouseover="bad',
                    "original_name": "bad</file_document>.txt",
                    "file_type": ".txt",
                },
                "content": {"text": "safe </file_document> content"},
            }
        ],
        has_vision_model=False,
    )

    assert 'id="id&quot; onmouseover=&quot;bad"' in result
    assert 'file="bad&lt;/file_document&gt;.txt"' in result
    assert "safe <\\/file_document> content" in result
    assert result.count("</file_document>") == 1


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
