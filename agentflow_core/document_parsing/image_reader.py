"""Native image validation/normalization, safe to import in the limited parser worker."""

from dataclasses import dataclass
import io
from pathlib import Path
import warnings

from PIL import Image

from agentflow_core.image_formats import (
    AUTO_HIGH_DETAIL_FILE_SIZE_THRESHOLD,
    AUTO_HIGH_DETAIL_SIZE_THRESHOLD,
    IMAGE_FORMATS,
    MAX_IMAGE_DIMENSION,
    MAX_IMAGE_FRAMES,
    MAX_IMAGE_PIXELS,
    MAX_IMAGE_SIZE,
    MAX_IMAGE_TOTAL_PIXELS,
    NORMALIZED_IMAGE_MAX_EDGE,
    NORMALIZED_IMAGE_MAX_ENCODED_BYTES,
)


@dataclass(frozen=True, slots=True)
class ImageMetadata:
    """Validated metadata for an image that is safe to forward to vision."""

    width: int
    height: int
    format: str
    frame_count: int


def inspect_image_file(file_path: str, *, max_file_size: int = MAX_IMAGE_SIZE) -> ImageMetadata:
    """Decode and validate an image within AgentFlow's resource ceilings.

    The extension selects the only Pillow decoder allowed for the file. Header
    checks run before pixel allocation, then ``verify`` and ``load`` reject
    malformed or truncated content before it can be forwarded to a provider.
    """
    path = Path(file_path)
    if not path.exists():
        raise ValueError("Image file does not exist")

    file_size = path.stat().st_size
    if file_size <= 0:
        raise ValueError("Image file is empty")
    if file_size > max_file_size:
        raise ValueError(f"Image exceeds the {max_file_size:,}-byte limit")

    image_format = IMAGE_FORMATS.get(path.suffix.lower())
    if image_format is None:
        raise ValueError("Unsupported image format")
    expected_format = image_format.pillow_format

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path, formats=[expected_format]) as image:
                width, height = image.size
                format_name = image.format or "unknown"
                frame_count = int(getattr(image, "n_frames", 1))

                if format_name != expected_format:
                    raise ValueError("Image content does not match its file extension")
                if width <= 0 or height <= 0:
                    raise ValueError("Image dimensions must be positive")
                if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
                    raise ValueError(f"Image dimensions exceed {MAX_IMAGE_DIMENSION:,} pixels")

                pixels_per_frame = width * height
                if pixels_per_frame > MAX_IMAGE_PIXELS:
                    raise ValueError(f"Image exceeds the {MAX_IMAGE_PIXELS:,}-pixel limit")
                if frame_count <= 0 or frame_count > MAX_IMAGE_FRAMES:
                    raise ValueError(f"Image exceeds the {MAX_IMAGE_FRAMES}-frame limit")
                if pixels_per_frame * frame_count > MAX_IMAGE_TOTAL_PIXELS:
                    raise ValueError(f"Image exceeds the {MAX_IMAGE_TOTAL_PIXELS:,}-total-pixel limit")

                image.verify()

            # ``verify`` intentionally invalidates its image object. Reopen and
            # decode every accepted frame so truncated pixel data cannot pass a
            # header-only check and reach the vision provider.
            with Image.open(path, formats=[expected_format]) as image:
                for frame_index in range(frame_count):
                    image.seek(frame_index)
                    image.load()

    except Exception as exc:  # noqa: BLE001 - the untrusted decoder boundary must fail closed
        raise ValueError("Invalid or unsafe image file") from exc

    return ImageMetadata(width=width, height=height, format=format_name, frame_count=frame_count)


def get_image_mime_type(file_path: str) -> str:
    """Return the MIME type of a supported image extension; raise ``ValueError`` for any other extension."""
    image_format = IMAGE_FORMATS.get(Path(file_path).suffix.lower())
    if image_format is None:
        raise ValueError("Unsupported image format")
    return image_format.mime_type


def detail_for_image(metadata: ImageMetadata, file_size: int) -> str:
    """Choose a detail level: "high" for large images and very small files (likely simple graphics), else "low"."""
    if (
        metadata.width > AUTO_HIGH_DETAIL_SIZE_THRESHOLD
        or metadata.height > AUTO_HIGH_DETAIL_SIZE_THRESHOLD
        or file_size < AUTO_HIGH_DETAIL_FILE_SIZE_THRESHOLD
    ):
        return "high"
    return "low"


def _encoded_size(data: bytes) -> int:
    return 4 * ((len(data) + 2) // 3)


def normalized_image(file_path: str, metadata: ImageMetadata) -> tuple[bytes, str]:
    """The image as every provider receives it: ``(bytes, MIME type)`` within the normalized edge and size.

    An image already inside both limits keeps its original bytes. A larger one is scaled to the edge limit (first
    frame only) and re-encoded: PNG stays PNG while it fits, anything else or an oversized PNG becomes JPEG at quality
    85 on white, scaled down further until it fits. The output depends only on the input bytes.
    """
    original = Path(file_path).read_bytes()
    if (
        max(metadata.width, metadata.height) <= NORMALIZED_IMAGE_MAX_EDGE
        and _encoded_size(original) <= NORMALIZED_IMAGE_MAX_ENCODED_BYTES
    ):
        return original, get_image_mime_type(file_path)

    with Image.open(file_path, formats=[IMAGE_FORMATS[Path(file_path).suffix.lower()].pillow_format]) as image:
        image.seek(0)
        frame = image.convert("RGBA") if "A" in image.getbands() or image.mode == "P" else image.convert("RGB")
    scale = min(1.0, NORMALIZED_IMAGE_MAX_EDGE / max(frame.size))
    as_png = metadata.format == "PNG"
    while True:
        size = (max(1, round(frame.width * scale)), max(1, round(frame.height * scale)))
        resized = frame.resize(size, Image.Resampling.LANCZOS) if size != frame.size else frame
        buffer = io.BytesIO()
        if as_png:
            resized.save(buffer, format="PNG", optimize=True)
            mime_type = "image/png"
        else:
            flattened = Image.new("RGB", resized.size, "white")
            flattened.paste(resized, mask=resized.getchannel("A") if resized.mode == "RGBA" else None)
            flattened.save(buffer, format="JPEG", quality=85, optimize=True)
            mime_type = "image/jpeg"
        data = buffer.getvalue()
        if _encoded_size(data) <= NORMALIZED_IMAGE_MAX_ENCODED_BYTES:
            return data, mime_type
        if as_png:
            as_png = False
        else:
            scale *= 0.8
