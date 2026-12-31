"""Tenant brand uploads live independently of the regenerable website profile."""

import base64
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from typing import Literal
from zipfile import BadZipFile

from PIL import Image

from agentflow_core.document_parsing.native_parser import run_native_parser_bytes
from agentflow_core.first_party.brand import fonts
from agentflow_core.knowledge.sources.slide_deck import render_reference
from agentflow_core.knowledge.sources.slide_package import rasterize_svg
from agentflow_core.storage.s3_service import build_s3_key, get_s3_service

MediaKind = Literal["logos", "photography", "illustrations", "backgrounds", "fonts", "presentations"]
MAX_REFERENCE_BYTES = 16_000_000
MAX_BYTES = 4_000_000
_PREFIX = build_s3_key("attachments", "brand-media") + "/"
MEDIA_NAME = r"^[a-f0-9]{64}-[\w .-]{1,80}\.(png|jpeg|ttf|pptx)$"


IMAGE_ERROR = "Use a static PNG, JPEG, WebP or self-contained SVG up to 4 MB and 16 megapixels."


def prepare_image(data: bytes) -> tuple[bytes, str]:
    """Keep original PNG/JPEG bytes and convert other brand artwork for slide embeds."""
    if len(data) > MAX_BYTES:
        raise ValueError(IMAGE_ERROR)
    if data.removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"<"):
        data = rasterize_svg(data, max_image_side=2048)
    try:
        with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as image:
            if image.width * image.height > 16_000_000 or getattr(image, "is_animated", False):
                raise ValueError
            if image.format == "WEBP":
                output = BytesIO()
                image.save(output, format="PNG")
                data = output.getvalue()
            else:
                image.verify()
            if len(data) > MAX_BYTES:
                raise ValueError
            return data, "jpeg" if image.format == "JPEG" else "png"
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise ValueError(IMAGE_ERROR) from exc


async def list_uploads(tenant: str) -> list[str]:
    rows = await get_s3_service(tenant).list_files(prefix=_PREFIX)
    return [row["key"].removeprefix(_PREFIX) for row in rows]


async def save_upload(tenant: str, kind: MediaKind, filename: str, data: bytes) -> str:
    if kind == "fonts":
        return await fonts.store(tenant, data)
    stem = re.sub(r"[^\w-]+", "-", Path(filename).stem).strip("-")[:80] or "asset"
    if kind == "presentations":
        if len(data) > MAX_REFERENCE_BYTES or Path(filename).suffix.lower() != ".pptx":
            raise ValueError("Expected PowerPoint reference")
        try:
            pdf, style = await render_reference(data)
        except BadZipFile as exc:
            raise ValueError("Invalid PowerPoint file") from exc
        name = f"{sha256(data).hexdigest()}-{stem}.pptx"
        # One private derivative per upload. Never retain the original or expose it as reusable artwork.
        record = json.dumps({**style, "pdf": base64.b64encode(pdf).decode()}).encode()
        await get_s3_service(tenant).upload_bytes(
            record, "attachments", "brand-media", kind, name, content_type="application/json"
        )
        return f"{kind}/{name}"
    data, ext = prepare_image(data)
    name = f"{sha256(data).hexdigest()}-{stem}.{ext}"
    await get_s3_service(tenant).upload_bytes(
        data, "attachments", "brand-media", kind, name, content_type=f"image/{ext}"
    )
    return f"{kind}/{name}"


async def remove_upload(tenant: str, kind: MediaKind, name: str) -> None:
    await get_s3_service(tenant).delete_file(f"{_PREFIX}{kind}/{name}")


async def read_upload(tenant: str, source: str) -> bytes:
    if source.startswith(("fonts/", "presentations/")) or source not in await list_uploads(tenant):
        raise ValueError("Unknown brand image")
    return await get_s3_service(tenant).download_bytes(_PREFIX + source, max_bytes=MAX_BYTES)


async def reference_pages(tenant: str, source: str, start: int | None) -> dict:
    if (
        not source.startswith("presentations/")
        or not re.fullmatch(MEDIA_NAME, source.removeprefix("presentations/"))
        or not source.endswith(".pptx")
    ):
        raise ValueError("Use a presentation key from find_presentation_images")
    if source not in await list_uploads(tenant):
        raise ValueError("Reference is no longer available")
    record = json.loads(await get_s3_service(tenant).download_bytes(_PREFIX + source, max_bytes=22_000_000))
    if start is not None and not 1 <= start <= record["total"]:
        raise ValueError("Page outside presentation")
    total = record["total"]
    pages = (
        sorted({1 + round(i * (total - 1) / 3) for i in range(4)})
        if start is None
        else list(range(start, min(start + 4, total + 1)))
    )
    images = await run_native_parser_bytes("pdf_render", base64.b64decode(record.pop("pdf")), numbers=pages, crop=None)
    return {**record, "pages": pages, "images": [base64.b64encode(im).decode() for im in images]}
