"""Security contracts for decoding attacker-controlled image attachments."""

from __future__ import annotations

import asyncio
from io import BytesIO
import struct
import zlib

from PIL import Image
import pytest

from framework.attachments import parsers as parsers_module
from framework.attachments.parsers import ImageParser
from framework.vision.image_utils import inspect_image_file
from framework.vision.types import MAX_IMAGE_DIMENSION, MAX_IMAGE_FRAMES

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.security]


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    checksum = zlib.crc32(chunk_type)
    checksum = zlib.crc32(payload, checksum)
    return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", checksum)


def _png_with_dimensions(width: int, height: int) -> bytes:
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    compressed_pixel = zlib.compress(b"\x00\x00\x00\x00")
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", compressed_pixel)
        + _png_chunk(b"IEND", b"")
    )


@pytest.mark.parametrize(
    ("extension", "image_format"),
    [(".jpg", "JPEG"), (".jpeg", "JPEG"), (".png", "PNG"), (".webp", "WEBP")],
)
def test_supported_attachment_images_are_fully_decoded(tmp_path, extension: str, image_format: str) -> None:
    image_path = tmp_path / f"valid{extension}"
    Image.new("RGB", (8, 6), color="red").save(image_path, image_format)

    metadata = inspect_image_file(str(image_path))

    assert metadata.width == 8
    assert metadata.height == 6
    assert metadata.format == image_format
    assert metadata.frame_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extension", "image_format"),
    [(".jpg", "JPEG"), (".png", "PNG"), (".webp", "WEBP")],
)
async def test_truncated_attachment_never_reaches_vision(
    tmp_path,
    monkeypatch,
    extension: str,
    image_format: str,
) -> None:
    image_path = tmp_path / f"truncated{extension}"
    buffer = BytesIO()
    Image.new("RGB", (64, 64), color="red").save(buffer, image_format)
    encoded = buffer.getvalue()
    image_path.write_bytes(encoded[: len(encoded) // 2])
    parser = ImageParser()

    async def _unexpected_analysis(*_args, **_kwargs):
        raise AssertionError("truncated images must not reach vision")

    monkeypatch.setattr(parser.vision_analyzer, "analyze_image_from_path", _unexpected_analysis)

    result = await parser.parse(str(image_path))

    assert result == {
        "text": f"Error reading image file: {image_path.name}",
        "structured": None,
        "summary": "Error reading image file",
    }


@pytest.mark.asyncio
async def test_decompression_bomb_header_never_reaches_vision(tmp_path, monkeypatch) -> None:
    image_path = tmp_path / "bomb.png"
    image_path.write_bytes(_png_with_dimensions(50_000, 50_000))
    parser = ImageParser()

    async def _unexpected_analysis(*_args, **_kwargs):
        raise AssertionError("decompression bombs must not reach vision")

    monkeypatch.setattr(parser.vision_analyzer, "analyze_image_from_path", _unexpected_analysis)

    result = await parser.parse(str(image_path))

    assert result["summary"] == "Error reading image file"
    assert result["structured"] is None


@pytest.mark.asyncio
async def test_dimension_limit_rejects_valid_skinny_image_before_vision(tmp_path, monkeypatch) -> None:
    image_path = tmp_path / "too-wide.png"
    Image.new("RGB", (MAX_IMAGE_DIMENSION + 1, 1), color="red").save(image_path, "PNG")
    parser = ImageParser()

    async def _unexpected_analysis(*_args, **_kwargs):
        raise AssertionError("over-dimension images must not reach vision")

    monkeypatch.setattr(parser.vision_analyzer, "analyze_image_from_path", _unexpected_analysis)

    result = await parser.parse(str(image_path))

    assert result["summary"] == "Error reading image file"
    assert result["structured"] is None


@pytest.mark.asyncio
async def test_frame_limit_rejects_animated_webp_before_vision(tmp_path, monkeypatch) -> None:
    image_path = tmp_path / "too-many-frames.webp"
    frames = [Image.new("RGB", (2, 2), color=(index, 0, 0)) for index in range(MAX_IMAGE_FRAMES + 1)]
    frames[0].save(
        image_path,
        "WEBP",
        save_all=True,
        append_images=frames[1:],
        duration=10,
        lossless=True,
    )
    parser = ImageParser()

    async def _unexpected_analysis(*_args, **_kwargs):
        raise AssertionError("over-frame images must not reach vision")

    monkeypatch.setattr(parser.vision_analyzer, "analyze_image_from_path", _unexpected_analysis)

    result = await parser.parse(str(image_path))

    assert result["summary"] == "Error reading image file"
    assert result["structured"] is None


@pytest.mark.asyncio
async def test_image_processing_timeout_fails_closed(tmp_path, monkeypatch) -> None:
    image_path = tmp_path / "slow.png"
    Image.new("RGB", (1, 1), color="red").save(image_path, "PNG")
    parser = ImageParser()

    async def _timed_out(_file_path: str, **_kwargs):
        raise asyncio.TimeoutError

    async def _unexpected_analysis(*_args, **_kwargs):
        raise AssertionError("timed-out images must not reach vision")

    monkeypatch.setattr(parsers_module, "inspect_image_file_async", _timed_out)
    monkeypatch.setattr(parser.vision_analyzer, "analyze_image_from_path", _unexpected_analysis)

    result = await parser.parse(str(image_path))

    assert result["summary"] == "Error reading image file"
    assert result["structured"] is None
