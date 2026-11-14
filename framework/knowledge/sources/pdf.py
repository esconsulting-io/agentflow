"""PDF text extraction for knowledge ingestion."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
import tempfile
from typing import TYPE_CHECKING

from framework.knowledge.sources.image_text import (
    ImageTextConfig,
    ImageTextExtractionError,
    PdfDetailRegionImageTextConfig,
    PdfPageImageTextConfig,
    PdfRegionImageTextConfig,
    PdfTableRegionImageTextConfig,
    transcribe_document_image,
)
from framework.utils.timeout_utils import run_with_timeout

if TYPE_CHECKING:
    import pypdfium2 as pdfium

    from framework.knowledge.sources.image_text_cache import ImageTextCache
    from framework.utils.pdf_pages import Box


@dataclass(frozen=True)
class _PdfImageRegion:
    page_index: int
    region_number: int
    bbox: Box
    image_sha256: str
    image_offset: int
    image_length: int


async def read_pdf(
    file_path: str,
    *,
    image_text: ImageTextConfig | None = None,
    tenant_id: str | None = None,
    image_text_cache: ImageTextCache | None = None,
) -> tuple[str, dict]:
    """Reads a PDF file and returns its text content with metadata."""

    if image_text is not None and not tenant_id:
        raise ValueError("Image transcription requires an explicit tenant")
    if image_text_cache is not None and (
        image_text_cache.binding.policy != image_text or image_text_cache.binding.tenant_id != tenant_id
    ):
        raise ValueError("Image transcription cache differs from the requested policy or tenant")

    def read_sync() -> tuple[list[str], list[int], list[_PdfImageRegion], dict]:
        from framework.utils import pdf_pages

        page_texts = []
        image_pages = []
        image_regions = []
        captured_images = {}
        with pdf_pages.open_pdf(file_path) as doc:
            info = doc.get_metadata_dict(skip_empty=False)
            metadata = {
                "page_count": len(doc),
                "title": info["Title"],
                "author": info["Author"],
                "subject": info["Subject"],
                "creator": info["Creator"],
                "producer": info["Producer"],
                "creation_date": info["CreationDate"],
                "modification_date": info["ModDate"],
            }
            for page_num in range(len(doc)):
                page = doc[page_num]
                page_texts.append(pdf_pages.page_text(page))
                if isinstance(image_text, PdfPageImageTextConfig) and pdf_pages.image_boxes(page):
                    image_pages.append(page_num)
                elif isinstance(
                    image_text,
                    (PdfRegionImageTextConfig, PdfTableRegionImageTextConfig, PdfDetailRegionImageTextConfig),
                ):
                    words = (
                        pdf_pages.word_boxes(page)
                        if image_text.version in ("pdf-region-v3", "pdf-region-v4", "pdf-region-v5")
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
                            if len(captured_images) == image_text.max_regions:
                                raise ImageTextExtractionError(
                                    f"The file exceeds its {image_text.max_regions}-region image processing budget; "
                                    "split the document"
                                )
                            captured_images[digest] = (image_buffer.tell(), len(rendered))
                            image_buffer.write(rendered)
                        offset, length = captured_images[digest]
                        image_regions.append(_PdfImageRegion(page_num, region_number, bbox, digest, offset, length))
            if isinstance(image_text, PdfPageImageTextConfig) and len(image_pages) > image_text.max_pages:
                raise ImageTextExtractionError(
                    f"The file exceeds its {image_text.max_pages}-page image processing budget; split the document"
                )
            return page_texts, image_pages, image_regions, metadata

    def read_captured_image(region: _PdfImageRegion) -> bytes:
        image_buffer.seek(region.image_offset)
        return image_buffer.read(region.image_length)

    # Retain the exact preflight renders on disk. A parser's render cache can change
    # subsequent pixels even when the source is unchanged; holding every PNG in RAM
    # would instead make peak memory grow with the region budget.
    with tempfile.TemporaryFile(prefix="kb_pdf_images_") as image_buffer:
        page_texts, image_pages, image_regions, metadata = await run_with_timeout(
            read_sync,
            timeout_type="general",
            wrap_errors=False,
        )
        if image_text is not None and image_pages:
            assert tenant_id is not None
            transcriptions = {}
            receipts = []
            page_images = []
            for page_number in image_pages:
                image = await run_with_timeout(
                    _render_pdf_page, file_path, page_number, timeout_type="general", wrap_errors=False
                )
                digest = hashlib.sha256(image).hexdigest()
                page_images.append((page_number, digest, image_buffer.tell(), len(image)))
                image_buffer.write(image)
            if image_text_cache is not None:
                await image_text_cache.load({item[1] for item in page_images})
            for page_number, digest, offset, length in page_images:
                if digest not in transcriptions:
                    image_buffer.seek(offset)
                    image = image_buffer.read(length)
                    transcriptions[digest] = (
                        await image_text_cache.transcribe(image)
                        if image_text_cache is not None
                        else await transcribe_document_image(image, config=image_text, tenant_id=tenant_id)
                    )
                result = transcriptions[digest]
                if result.text:
                    page_texts[page_number] += f"\n[Image transcription, page {page_number + 1}]\n{result.text}"
                receipts.append(
                    {
                        "page_number": page_number + 1,
                        "image_sha256": result.image_sha256,
                        "usage_event_key": result.usage_event_key,
                    }
                )
            metadata["image_text"] = {"version": image_text.version, "model": image_text.model, "pages": receipts}
        if image_text is not None and image_regions:
            assert tenant_id is not None
            transcriptions = {}
            receipts = []
            if image_text_cache is not None:
                await image_text_cache.load({region.image_sha256 for region in image_regions})
            for region in image_regions:
                if region.image_sha256 not in transcriptions:
                    image = await run_with_timeout(
                        read_captured_image,
                        region,
                        timeout_type="general",
                        wrap_errors=False,
                    )
                    if hashlib.sha256(image).hexdigest() != region.image_sha256:
                        raise ImageTextExtractionError("The captured PDF image is corrupt; retry processing")
                    transcriptions[region.image_sha256] = (
                        await image_text_cache.transcribe(image)
                        if image_text_cache is not None
                        else await transcribe_document_image(image, config=image_text, tenant_id=tenant_id)
                    )
                result = transcriptions[region.image_sha256]
                if result.text:
                    page_texts[region.page_index] += (
                        f"\n[Image transcription, page {region.page_index + 1}, region {region.region_number}]\n"
                        f"{result.text}"
                    )
                receipts.append(
                    {
                        "page_number": region.page_index + 1,
                        "region_number": region.region_number,
                        "bbox": region.bbox,
                        "image_sha256": result.image_sha256,
                        "usage_event_key": result.usage_event_key,
                    }
                )
            metadata["image_text"] = {"version": image_text.version, "model": image_text.model, "regions": receipts}
    text_parts = []
    page_spans = []
    offset = 0
    for index, text in enumerate(page_texts):
        if not text.strip():
            continue
        part = f"\n\n--- Page {index + 1} ---\n\n{text}"
        page_spans.append((index + 1, offset, offset + len(part)))
        text_parts.append(part)
        offset += len(part) + 1
    if image_text is not None:
        metadata["image_text_page_spans"] = page_spans
    return "\n".join(text_parts), metadata


def _render_pdf_page(file_path: str, page_number: int) -> bytes:
    """Own the parser within the offloaded call; retain only one bounded page image."""
    from framework.utils import pdf_pages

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
    from framework.utils import pdf_pages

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
    from framework.utils import pdf_pages

    # Image bboxes are unrotated; render clips use the rendered page's coordinates.
    clip = _intersect(pdf_pages.to_rendered(page, bbox), (0.0, 0.0, *page.get_size()))
    if _is_empty(clip):
        return None
    width, height = clip[2] - clip[0], clip[3] - clip[1]
    # Region policies: 300 DPI with headroom for rounding at the 3,072-side / 4M-pixel bounds.
    scale = min(300 / 72, 3070 / width, 3070 / height, math.sqrt(3_990_000 / (width * height)))
    return pdf_pages.render_png(page, scale, clip=clip)
