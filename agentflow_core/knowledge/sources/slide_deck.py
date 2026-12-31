"""Shared, provider-free PowerPoint assets for search and answer-time vision.

One immutable archive belongs to the retained original. It contains the rendered
PDF and native/OCR evidence by physical slide; model-generated captions are not
an ingestion prerequisite. Cache identity includes the published source checksum,
so a later replacement at the same object key cannot reuse stale visuals.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import hashlib
import json
from pathlib import Path
import shutil
import tempfile

from agentflow_core.document_parsing.native_parser import run_native_binary_job, run_native_parser
from agentflow_core.document_parsing.pdf_render import RENDER_WIDTH
from agentflow_core.document_parsing.presentation_worker import run_presentation
from agentflow_core.document_parsing.slide_archive import MAX_DECK_BYTES, MAX_DECK_SLIDES, SlideDeck, decoded_slide_deck
from agentflow_core.document_parsing.slide_errors import SlidePreparationError
from agentflow_core.knowledge.sources.pptx import read_powerpoint
from agentflow_core.storage.kb_storage_writes import capture_kb_storage_identity
from agentflow_core.storage.s3_service import get_s3_service, is_s3_object_missing_error
from agentflow_core.storage.slide_asset_keys import ASSET_SUFFIX
from agentflow_core.utils.async_tasks import await_cancellation_safe
from agentflow_core.utils.loop_local import LoopKeyed, LoopLocal

MAX_VIEW_PAGES = 8
# Conversion/OCR is CPU-heavy. Bound it independently from provider concurrency.
_render_slots: LoopLocal[asyncio.Semaphore] = LoopLocal(lambda: asyncio.Semaphore(2), while_used=True)


def _render_capacity() -> asyncio.Semaphore:
    return _render_slots.get()


# Per loop and (tenant, key); a gate lives while a preparation holds or waits on it.
_preparation_gates: LoopKeyed[tuple[str, str], asyncio.Lock] = LoopKeyed(asyncio.Lock)


@asynccontextmanager
async def _single_flight(tenant: str, key: str) -> AsyncIterator[None]:
    async with _preparation_gates.get((tenant, key)):
        yield


def asset_key(original_key: str, original_sha256: str) -> str:
    if len(original_sha256) != 64 or any(char not in "0123456789abcdef" for char in original_sha256):
        raise ValueError("Slide original checksum must be a SHA-256 hex digest")
    return original_key + "." + original_sha256 + ASSET_SUFFIX


async def load_slide_deck(tenant: str, original_key: str, original_sha256: str) -> SlideDeck | None:
    """One read, no rebuilding on reads. Only a missing object is a cache miss."""
    try:
        payload = await get_s3_service(tenant).download_bytes(
            asset_key(original_key, original_sha256), max_bytes=MAX_DECK_BYTES
        )
    except Exception as exc:
        if is_s3_object_missing_error(exc):
            return None
        raise
    decoded = await run_native_binary_job(
        "slide_decode", payload=payload, original_key=original_key, original_sha256=original_sha256
    )
    del payload
    return await await_cancellation_safe(asyncio.to_thread(decoded_slide_deck, decoded))


async def _convert(source: Path, directory: Path, *, include_hidden: bool = True) -> Path:
    executable = shutil.which("soffice")
    if executable is None:
        raise SlidePreparationError("PowerPoint visual processing is unavailable. Contact an administrator.")
    profile = directory / "profile"
    profile.mkdir()
    # Never run document macros or update linked content in the converter profile.
    user = profile / "user"
    user.mkdir()
    (user / "registrymodifications.xcu").write_text(
        '<?xml version="1.0"?><oor:items xmlns:oor="http://openoffice.org/2001/registry">'
        '<item oor:path="/org.openoffice.Office.Common/Security/Scripting">'
        '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop></item>'
        '<item oor:path="/org.openoffice.Office.Common/Load">'
        '<prop oor:name="UpdateDocMode" oor:op="fuse"><value>0</value></prop></item></oor:items>'
    )
    arguments = [
        f"-env:UserInstallation={profile.as_uri()}",
        "--headless",
        "--nologo",
        "--nodefault",
        "--norestore",
        "--convert-to",
        'pdf:impress_pdf_Export:{"ExportHiddenSlides":{"type":"boolean","value":"true"}}'
        if include_hidden
        else "pdf:impress_pdf_Export",
        "--outdir",
        str(directory),
        str(source),
    ]
    try:
        await run_native_parser(
            "office_convert", str(source), executable=executable, arguments=arguments, wall_seconds=120
        )
    except TimeoutError as exc:
        raise SlidePreparationError("PowerPoint rendering timed out. Reduce the deck size and retry.") from exc
    output = directory / (source.stem + ".pdf")
    if not output.is_file():
        raise SlidePreparationError("PowerPoint rendering failed")
    return output


async def render_reference(payload: bytes, *, template: bool = False) -> tuple[bytes, dict]:
    """Use the same isolated converter as knowledge sources, excluding hidden slides and notes."""
    async with _render_capacity():
        with tempfile.TemporaryDirectory(prefix="agentflow-reference-") as temp:
            directory = Path(temp)
            source = directory / "deck.pptx"
            prepared = await run_native_binary_job("pptx_prepare", payload=payload, max_image_side=RENDER_WIDTH)
            await asyncio.to_thread(source.write_bytes, prepared)
            style = await run_native_parser("pptx", str(source), reference_style=True)
            if template:
                style["template"] = await run_presentation(
                    json.dumps({"template": base64.b64encode(prepared).decode()}).encode()
                )
                if len(style["template"]["slides"]) != style["total"]:
                    raise ValueError("Template contains unsupported slides")
            pdf = await _convert(source, directory, include_hidden=False)
            if pdf.stat().st_size > 16_000_000:
                raise ValueError("Presentation preview exceeds 16 MB")
            if await run_native_parser("pdf_info", str(pdf)) != style["total"]:
                raise ValueError("Presentation preview page count mismatch")
            return await asyncio.to_thread(pdf.read_bytes), style


async def prepare_slide_deck(
    tenant: str, original_key: str, original_sha256: str, *, file_path: str | None = None
) -> SlideDeck:
    """Explicit preparation operation, shared by ingestion workers and slide tools."""
    asset_key(original_key, original_sha256)

    incarnation = await capture_kb_storage_identity(tenant, original_key)
    if file_path is not None:

        def local_hash() -> str:
            with Path(file_path).open("rb") as original:
                return hashlib.file_digest(original, "sha256").hexdigest()

        if await asyncio.to_thread(local_hash) != original_sha256:
            raise ValueError("PowerPoint bytes do not match the retained original checksum")
    existing = await load_slide_deck(tenant, original_key, original_sha256)
    if existing is not None:
        return existing
    async with _single_flight(tenant, asset_key(original_key, original_sha256)), _render_capacity():
        # Recheck after capacity admission to reuse a worker/concurrent winner.
        existing = await load_slide_deck(tenant, original_key, original_sha256)
        if existing is not None:
            return existing
        with tempfile.TemporaryDirectory(prefix="agentflow-slides-") as temp:
            directory = Path(temp)
            source = directory / "deck.pptx"
            if file_path is None:
                payload = await get_s3_service(tenant).download_bytes(original_key, max_bytes=MAX_DECK_BYTES)
            else:
                if (await asyncio.to_thread(Path(file_path).stat)).st_size > MAX_DECK_BYTES:
                    raise SlidePreparationError("PowerPoint exceeds the rendering byte limit")
                payload = await asyncio.to_thread(Path(file_path).read_bytes)
            if hashlib.sha256(payload).hexdigest() != original_sha256:
                raise ValueError("PowerPoint bytes do not match the retained original checksum")
            render_payload = await run_native_binary_job(
                "pptx_prepare",
                payload=payload,
                max_image_side=RENDER_WIDTH,
            )
            await asyncio.to_thread(source.write_bytes, render_payload)
            text, metadata = await read_powerpoint(str(source))
            if not 1 <= metadata["slide_count"] <= MAX_DECK_SLIDES:
                raise SlidePreparationError(f"Visual preparation supports 1–{MAX_DECK_SLIDES} slides")
            native = [text[start:end] for _, start, end in metadata["slide_spans"]]
            pdf_path = await _convert(source, directory)
            archive = await run_native_binary_job(
                "slide_archive",
                str(pdf_path),
                native=native,
                original_key=original_key,
                original_hash=original_sha256,
                ocr_executable=shutil.which("tesseract"),
            )
            await get_s3_service(tenant).upload_bytes_if_absent(
                archive,
                asset_key(original_key, original_sha256),
                content_type="application/zip",
                expected_kb_created_at=incarnation,
            )
            # Deletion removes the original before its derivative. This check
            # also covers a renderer that finishes after deletion already ran.
            service = get_s3_service(tenant)
            if not await service.file_exists(original_key):
                await service.delete_file(asset_key(original_key, original_sha256))
                raise SlidePreparationError("The PowerPoint original was removed during visual preparation")
        winner = await load_slide_deck(tenant, original_key, original_sha256)
        if winner is None:
            raise SlidePreparationError("Prepared slide assets were not retained")
        return winner
