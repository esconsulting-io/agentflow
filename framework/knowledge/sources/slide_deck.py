"""Shared, provider-free PowerPoint assets for search and answer-time vision.

One immutable archive belongs to the retained original. It contains the rendered
PDF and native/OCR evidence by physical slide; model-generated captions are not
an ingestion prerequisite. Cache identity includes the published source checksum,
so a later replacement at the same object key cannot reuse stale visuals.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import shutil
import tempfile
from weakref import WeakValueDictionary

from framework.document_parsing.native_parser import run_native_binary_job, run_native_parser
from framework.document_parsing.pdf_render import (
    RENDER_WIDTH as RENDER_WIDTH,
    SlideCrop as SlideCrop,
    render_pages as render_pages,
)
from framework.document_parsing.slide_archive import (
    MAX_DECK_BYTES as MAX_DECK_BYTES,
    MAX_DECK_SLIDES as MAX_DECK_SLIDES,
    DeckManifest as DeckManifest,
    SlideDeck as SlideDeck,
    SlideEvidence as SlideEvidence,
    _ocr_image as _ocr_image,
    _read_archive as _read_archive,
    _render_archive as _render_archive,
    decoded_slide_deck,
)
from framework.knowledge.sources.pptx import read_powerpoint
from framework.knowledge.sources.slide_asset_keys import ASSET_SUFFIX as ASSET_SUFFIX, ASSET_VERSION as ASSET_VERSION
from framework.knowledge.sources.slide_errors import SlidePreparationError
from framework.services.s3_service import get_s3_service, is_s3_object_missing_error
from framework.utils.async_tasks import await_cancellation_safe

MAX_VIEW_PAGES = 8
# Conversion/OCR is CPU-heavy. Bound it independently from provider concurrency.
_render_slots: WeakValueDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakValueDictionary()


def _render_capacity() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    return _render_slots.setdefault(loop, asyncio.Semaphore(2))


@dataclass
class _PreparationGate:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


_preparation_gates: dict[tuple[asyncio.AbstractEventLoop, str, str], _PreparationGate] = {}


@asynccontextmanager
async def _single_flight(tenant: str, key: str) -> AsyncIterator[None]:
    identity = (asyncio.get_running_loop(), tenant, key)
    gate = _preparation_gates.setdefault(identity, _PreparationGate())
    gate.users += 1
    try:
        async with gate.lock:
            yield
    finally:
        gate.users -= 1
        if gate.users == 0:
            _preparation_gates.pop(identity)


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


async def _convert(source: Path, directory: Path) -> Path:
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
        'pdf:impress_pdf_Export:{"ExportHiddenSlides":{"type":"boolean","value":"true"}}',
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


async def prepare_slide_deck(
    tenant: str, original_key: str, original_sha256: str, *, file_path: str | None = None
) -> SlideDeck:
    """Explicit preparation operation, shared by ingestion workers and slide tools."""
    asset_key(original_key, original_sha256)
    from framework.knowledge.kb_storage_writes import (  # noqa: PLC0415  # LAYER-1: knowledge.kb_storage_writes imports framework.knowledge back (cycle)
        capture_kb_storage_identity,
    )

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
