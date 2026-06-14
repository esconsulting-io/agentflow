"""Tests for ``framework.vision.content_parts`` content-part inspection helpers.

These pure helpers are the single source of truth for distinguishing
multimodal turns from text-only turns and for extracting the text portion of
a content-part list. They back the planning text view and the reflection
vision-gating decision, so their behaviour on malformed / mixed input is
load-bearing.
"""

import pytest

from framework.vision.content_parts import (
    content_has_media,
    content_text_length,
    extract_text_from_content,
)

pytestmark = pytest.mark.unit

_IMAGE_PART = {
    "type": "image_url",
    "image_url": {"url": "data:image/png;base64," + "A" * 12000, "detail": "low"},
}


def test_content_has_media_detects_image_url():
    assert content_has_media([{"type": "text", "text": "hi"}, _IMAGE_PART]) is True


def test_content_has_media_detects_responses_input_image():
    assert content_has_media([{"type": "input_image", "image_url": "data:image/png;base64,AAAA"}]) is True


def test_content_has_media_false_for_text_only_list():
    assert content_has_media([{"type": "text", "text": "hi"}]) is False


def test_content_has_media_false_for_plain_string():
    assert content_has_media("hi") is False


def test_extract_text_joins_text_parts_and_ignores_media():
    content = [
        {"type": "text", "text": "first"},
        _IMAGE_PART,
        {"type": "text", "text": "second"},
    ]
    assert extract_text_from_content(content) == "first\n\nsecond"


def test_extract_text_passes_strings_through():
    assert extract_text_from_content("plain") == "plain"


def test_extract_text_image_only_list_yields_empty_without_blob():
    # An image-only list has no text part; the base64 payload must not leak in.
    result = extract_text_from_content([_IMAGE_PART])
    assert result == ""
    assert "base64" not in result
    assert "data:image" not in result


def test_extract_text_empty_text_plus_image_yields_empty_without_blob():
    # A whitespace/empty text part next to an image still yields no blob.
    result = extract_text_from_content([{"type": "text", "text": ""}, _IMAGE_PART])
    assert result == ""
    assert "base64" not in result
    assert "data:image" not in result


def test_content_text_length_image_only_list_is_zero():
    # The base64 blob must not count against the text-length cap.
    assert content_text_length([_IMAGE_PART]) == 0


def test_content_text_length_ignores_image_payload():
    # The base64 blob in the image part must not count toward the text length.
    content = [{"type": "text", "text": "abc"}, _IMAGE_PART]
    assert content_text_length(content) == len("abc")


def test_content_text_length_of_plain_string():
    assert content_text_length("hello") == 5
