"""Local PDF text extraction; image transcription and provider accounting stay in the host."""

from __future__ import annotations

import hashlib
import math
from typing import TYPE_CHECKING

from pydantic import TypeAdapter

from agentflow_core.document_parsing.image_text_policy import (
    ImageTextConfig,
    ImageTextExtractionError,
    PdfDetailRegionImageTextConfig,
    PdfPageImageTextConfig,
    PdfRegionImageTextConfig,
    PdfTableRegionImageTextConfig,
)
from agentflow_core.utils import pdf_pages

if TYPE_CHECKING:
    import pypdfium2 as pdfium

    from agentflow_core.utils.pdf_pages import Box

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class PdfCapturedImage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    page_index: int = Field(ge=0)
    image_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    image_offset: int = Field(ge=0)
    image_length: int = Field(gt=0, le=64 * 1024 * 1024)


class PdfCapturedRegion(PdfCapturedImage):
    region_number: int = Field(ge=1)
    bbox: tuple[float, float, float, float]


class PdfImagePreflight(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    page_texts: list[str]
    page_images: list[PdfCapturedImage]
    image_regions: list[PdfCapturedRegion]
    metadata: dict[str, Any]

    def validate_capture(self, size: int) -> None:
        if any(
            image.page_index >= len(self.page_texts) or image.image_offset + image.image_length > size
            for image in [*self.page_images, *self.image_regions]
        ):
            raise ValueError("PDF parser returned an invalid image capture range")


def pdf_metadata(document: Any) -> dict:
    info = document.get_metadata_dict(skip_empty=False)
    return {
        "page_count": len(document),
        "title": info["Title"],
        "author": info["Author"],
        "subject": info["Subject"],
        "creator": info["Creator"],
        "producer": info["Producer"],
        "creation_date": info["CreationDate"],
        "modification_date": info["ModDate"],
    }


def format_pdf_pages(page_texts: list[str]) -> tuple[str, list[tuple[int, int, int]]]:
    parts, spans = [], []
    offset = 0
    for index, text in enumerate(page_texts):
        if not text.strip():
            continue
        part = f"\n\n--- Page {index + 1} ---\n\n{text}"
        spans.append((index + 1, offset, offset + len(part)))
        parts.append(part)
        offset += len(part) + 1
    return "\n".join(parts), spans


def read_pdf_text(
    file_path: str, *, style: Literal["knowledge", "attachment"], max_length: int | None = None
) -> tuple[str, dict]:

    with pdf_pages.open_pdf(file_path) as document:
        metadata = pdf_metadata(document) if style == "knowledge" else {"page_count": len(document)}
        pages = []
        length = 0
        truncated = False
        for index in range(len(document)):
            page = document[index]
            text = pdf_pages.page_text(page)
            if style == "knowledge" and "pdf_images_skipped" not in metadata and pdf_pages.has_images(page):
                metadata["pdf_images_skipped"] = True
            if style == "knowledge" or text.strip():
                pages.append(text)
                length += len(text)
                if style == "attachment" and max_length is not None and length >= max_length:
                    truncated = index < len(document) - 1
                    break
    if style == "knowledge":
        text, _spans = format_pdf_pages(pages)
        return text, metadata
    return "\n".join(pages), {**metadata, "page_truncated": truncated}


def _render_pdf_page(file_path: str, page_number: int) -> bytes:
    """Own the parser within the offloaded call; retain only one bounded page image."""

    # These rendering and transcription limits belong to the persisted pdf-page-v1 policy.
    with pdf_pages.open_pdf(file_path) as document:
        page = document[page_number]
        width, height = page.get_size()
        scale = min(2.0, 3072 / width, 3072 / height, math.sqrt(4_000_000 / (width * height)) * 0.999)
        return pdf_pages.render_png(page, scale)


def _intersect(first: Box, second: Box) -> Box:
    return max(first[0], second[0]), max(first[1], second[1]), min(first[2], second[2]), min(first[3], second[3])


def _is_empty(box: Box) -> bool:
    return box[0] >= box[2] or box[1] >= box[3]


def _complete_native_word_crop(page: pdfium.PdfPage, bbox: Box, words: list[Box]) -> Box:
    """Keep complete intersecting native words; newly exposed words also belong to the crop."""

    visible = (0.0, 0.0, *pdf_pages.unrotated_size(page))
    clip = _intersect(bbox, visible)
    if _is_empty(clip):
        return clip
    while True:
        expanded = clip
        for word in words:
            if not _is_empty(word) and not _is_empty(_intersect(word, clip)):
                expanded = (
                    min(expanded[0], word[0]),
                    min(expanded[1], word[1]),
                    max(expanded[2], word[2]),
                    max(expanded[3], word[3]),
                )
        expanded = _intersect(expanded, visible)
        if expanded == clip:
            return clip
        clip = expanded


def _render_region_on_page(page: pdfium.PdfPage, bbox: Box) -> bytes | None:
    """Render visible pixels so crops, masks, rotation and overlays participate in deduplication."""

    # Image bboxes are unrotated; render clips use the rendered page's coordinates.
    clip = _intersect(pdf_pages.to_rendered(page, bbox), (0.0, 0.0, *page.get_size()))
    if _is_empty(clip):
        return None
    width, height = clip[2] - clip[0], clip[3] - clip[1]
    # Region policies: 300 DPI with headroom for rounding at the 3,072-side / 4M-pixel bounds.
    scale = min(300 / 72, 3070 / width, 3070 / height, math.sqrt(3_990_000 / (width * height)))
    return pdf_pages.render_png(page, scale, clip=clip)


_IMAGE_TEXT_CONFIG_ADAPTER = TypeAdapter(ImageTextConfig)


def preflight_pdf_images(file_path: str, *, image_text: dict, image_output_path: str) -> dict:
    policy = _IMAGE_TEXT_CONFIG_ADAPTER.validate_python(image_text)
    with open(image_output_path, "w+b") as image_buffer:
        page_texts = []
        image_pages = []
        image_regions = []
        captured_images = {}
        with pdf_pages.open_pdf(file_path) as doc:
            metadata = pdf_metadata(doc)
            for page_num in range(len(doc)):
                page = doc[page_num]
                page_texts.append(pdf_pages.page_text(page))
                if isinstance(policy, PdfPageImageTextConfig) and pdf_pages.image_boxes(page):
                    image_pages.append(page_num)
                elif isinstance(
                    policy,
                    (PdfRegionImageTextConfig, PdfTableRegionImageTextConfig, PdfDetailRegionImageTextConfig),
                ):
                    words = (
                        pdf_pages.word_boxes(page)
                        if policy.version in ("pdf-region-v3", "pdf-region-v4", "pdf-region-v5")
                        else None
                    )
                    for region_number, bbox in enumerate(pdf_pages.image_boxes(page), 1):
                        if words is not None:
                            bbox = _complete_native_word_crop(page, bbox, words)
                        rendered = _render_region_on_page(page, bbox)
                        if rendered is None:  # The image occurrence lies outside the visible page.
                            continue
                        digest = hashlib.sha256(rendered).hexdigest()
                        if digest not in captured_images:
                            if len(captured_images) == policy.max_regions:
                                raise ImageTextExtractionError(
                                    f"The file exceeds its {policy.max_regions}-region image processing budget; "
                                    "split the document"
                                )
                            captured_images[digest] = (image_buffer.tell(), len(rendered))
                            image_buffer.write(rendered)
                        offset, length = captured_images[digest]
                        image_regions.append(
                            PdfCapturedRegion(
                                page_index=page_num,
                                region_number=region_number,
                                bbox=bbox,
                                image_sha256=digest,
                                image_offset=offset,
                                image_length=length,
                            )
                        )
            if isinstance(policy, PdfPageImageTextConfig) and len(image_pages) > policy.max_pages:
                raise ImageTextExtractionError(
                    f"The file exceeds its {policy.max_pages}-page image processing budget; split the document"
                )

        page_images = []
        for page_index in image_pages:
            image = _render_pdf_page(file_path, page_index)
            digest = hashlib.sha256(image).hexdigest()
            page_images.append(
                PdfCapturedImage(
                    page_index=page_index,
                    image_sha256=digest,
                    image_offset=image_buffer.tell(),
                    image_length=len(image),
                )
            )
            image_buffer.write(image)
        return PdfImagePreflight(
            page_texts=page_texts, page_images=page_images, image_regions=image_regions, metadata=metadata
        ).model_dump(mode="python")
