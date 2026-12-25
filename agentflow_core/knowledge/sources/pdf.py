"""PDF text extraction for knowledge ingestion."""

from __future__ import annotations

import hashlib
import tempfile
from typing import TYPE_CHECKING

from agentflow_core.document_parsing.image_text_policy import ImageTextConfig, ImageTextExtractionError
from agentflow_core.document_parsing.native_parser import read_native_document, run_native_parser
from agentflow_core.document_parsing.pdf_reader import PdfCapturedRegion, PdfImagePreflight, format_pdf_pages
from agentflow_core.knowledge.sources.image_text import transcribe_document_image
from agentflow_core.utils.timeout_utils import run_with_timeout

if TYPE_CHECKING:
    from agentflow_core.knowledge.sources.image_text_cache import ImageTextCache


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
    if image_text is None:
        return await read_native_document("pdf", file_path, style="knowledge")

    def read_captured_image(region: PdfCapturedRegion) -> bytes:
        image_buffer.seek(region.image_offset)
        return image_buffer.read(region.image_length)

    # Retain the exact preflight renders on disk. A parser's render cache can change
    # subsequent pixels even when the source is unchanged; holding every PNG in RAM
    # would instead make peak memory grow with the region budget.
    with tempfile.NamedTemporaryFile(prefix="kb_pdf_images_") as image_buffer:
        try:
            preflight = PdfImagePreflight.model_validate(
                await run_native_parser(
                    "pdf_preflight",
                    file_path,
                    image_text=image_text.model_dump(mode="python"),
                    image_output_path=image_buffer.name,
                )
            )
        except TimeoutError as exc:
            raise ImageTextExtractionError(
                "PDF image capture exceeded its time limit; split the document or retry processing"
            ) from exc
        image_buffer.seek(0, 2)
        preflight.validate_capture(image_buffer.tell())
        page_texts, image_regions, metadata = preflight.page_texts, preflight.image_regions, preflight.metadata
        image_pages = preflight.page_images
        if image_text is not None and image_pages:
            assert tenant_id is not None
            transcriptions = {}
            receipts = []
            page_images = [
                (item.page_index, item.image_sha256, item.image_offset, item.image_length) for item in image_pages
            ]
            if image_text_cache is not None:
                await image_text_cache.load({item[1] for item in page_images})
            for page_number, digest, offset, length in page_images:
                if digest not in transcriptions:
                    image_buffer.seek(offset)
                    image = image_buffer.read(length)
                    if hashlib.sha256(image).hexdigest() != digest:
                        raise ImageTextExtractionError("The captured PDF image is corrupt; retry processing")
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
                        **({"partly_unreadable": True} if result.partly_unreadable else {}),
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
                        **({"partly_unreadable": True} if result.partly_unreadable else {}),
                    }
                )
            metadata["image_text"] = {"version": image_text.version, "model": image_text.model, "regions": receipts}
    text, page_spans = format_pdf_pages(page_texts)
    if image_text is not None:
        metadata["image_text_page_spans"] = page_spans
    return text, metadata
