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
import io
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import zipfile

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, StrictStr, model_validator

from framework.knowledge.sources.pptx import read_powerpoint
from framework.knowledge.sources.slide_errors import SlidePreparationError
from framework.knowledge.sources.slide_package import prepare_render_package
from framework.services.s3_service import get_s3_service, is_s3_object_missing_error
from framework.utils.async_tasks import await_cancellation_safe

MAX_DECK_BYTES = 128 * 1024 * 1024
MAX_DECK_SLIDES = 200
MAX_VIEW_PAGES = 8
RENDER_WIDTH = 1600
ASSET_VERSION = "slides-v2"
ASSET_SUFFIX = f".{ASSET_VERSION}.zip"
# Conversion/OCR is CPU-heavy. Bound it independently from provider concurrency.
_render_slots = asyncio.Semaphore(2)


class SlideCrop(BaseModel):
    """Normalized page coordinates: top-left origin, with at most 50x magnification."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    left: StrictFloat = Field(ge=0, le=1)
    top: StrictFloat = Field(ge=0, le=1)
    right: StrictFloat = Field(ge=0, le=1)
    bottom: StrictFloat = Field(ge=0, le=1)

    @model_validator(mode="after")
    def nonempty_region(self) -> SlideCrop:
        if self.right - self.left < 0.02 or self.bottom - self.top < 0.02:
            raise ValueError("crop width and height must each span at least 0.02 of the slide")
        return self


@dataclass
class _PreparationGate:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


_preparation_gates: dict[tuple[str, str], _PreparationGate] = {}


@asynccontextmanager
async def _single_flight(tenant: str, key: str) -> AsyncIterator[None]:
    identity = (tenant, key)
    gate = _preparation_gates.setdefault(identity, _PreparationGate())
    gate.users += 1
    try:
        async with gate.lock:
            yield
    finally:
        gate.users -= 1
        if gate.users == 0:
            _preparation_gates.pop(identity)


class SlideEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    number: StrictInt = Field(ge=1, le=MAX_DECK_SLIDES)
    native_text: StrictStr
    ocr_text: StrictStr

    def text(self) -> str:
        return self.native_text + ("\n[Slide OCR; verify against the image]\n" + self.ocr_text if self.ocr_text else "")


class DeckManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    original_key: StrictStr = Field(min_length=1)
    original_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    pdf_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    slides: list[SlideEvidence] = Field(min_length=1, max_length=MAX_DECK_SLIDES)


@dataclass(frozen=True)
class SlideDeck:
    manifest: DeckManifest
    pdf: bytes
    checksum: str

    @property
    def text(self) -> str:
        return "\n\n".join(slide.text() for slide in self.manifest.slides)


def asset_key(original_key: str, original_sha256: str) -> str:
    if len(original_sha256) != 64 or any(char not in "0123456789abcdef" for char in original_sha256):
        raise ValueError("Slide original checksum must be a SHA-256 hex digest")
    return original_key + "." + original_sha256 + ASSET_SUFFIX


def _read_archive(payload: bytes, original_key: str, original_sha256: str) -> SlideDeck:
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            members = archive.namelist()
            if len(members) != 2 or set(members) != {"manifest.json", "slides.pdf"}:
                raise ValueError("Slide asset archive has invalid members")
            if sum(info.file_size for info in archive.infolist()) > MAX_DECK_BYTES:
                raise ValueError("Slide asset archive exceeds the extraction limit")
            manifest = DeckManifest.model_validate_json(archive.read("manifest.json"))
            pdf = archive.read("slides.pdf")
    except zipfile.BadZipFile as exc:
        raise ValueError("Slide asset archive is corrupt. Rebuild or re-upload this deck.") from exc
    if (
        manifest.original_key != original_key
        or manifest.original_sha256 != original_sha256
        or manifest.pdf_sha256 != hashlib.sha256(pdf).hexdigest()
    ):
        raise ValueError("Slide assets do not match their original or rendered checksum")
    if [s.number for s in manifest.slides] != list(range(1, len(manifest.slides) + 1)):
        raise ValueError("Slide assets have inconsistent physical slide numbers")
    return SlideDeck(manifest, pdf, hashlib.sha256(payload).hexdigest())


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
    return await asyncio.to_thread(_read_archive, payload, original_key, original_sha256)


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
    process = await asyncio.create_subprocess_exec(
        executable,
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
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        await asyncio.wait_for(process.wait(), timeout=120)
    except BaseException as exc:
        if process.returncode is None:
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
        if isinstance(exc, TimeoutError):
            raise SlidePreparationError("PowerPoint rendering timed out. Reduce the deck size and retry.") from exc
        raise
    output = directory / (source.stem + ".pdf")
    if process.returncode != 0 or not output.is_file():
        raise SlidePreparationError("PowerPoint rendering failed")
    return output


def _ocr_image(image: Path, dpi: int) -> str:
    """Local Tesseract OCR of one rendered slide; it makes no provider request."""
    executable = shutil.which("tesseract")
    if executable is None:
        raise SlidePreparationError("Slide OCR is unavailable or failed. Contact an administrator.")
    try:
        completed = subprocess.run(
            [executable, str(image), "stdout", "-l", "eng", "--dpi", str(dpi), "-c", "page_separator="],
            check=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as exc:
        raise SlidePreparationError("Slide OCR is unavailable or failed. Contact an administrator.") from exc
    return completed.stdout.decode("utf-8")


def _render_archive(pdf_path: Path, native: list[str], original_key: str, original_hash: str) -> bytes:
    from framework.utils import pdf_pages

    if pdf_path.stat().st_size > MAX_DECK_BYTES:
        raise SlidePreparationError("Rendered slide PDF exceeds the byte limit")
    pdf = pdf_path.read_bytes()
    # Full-page local OCR discovers screenshot text and preserves spatial text
    # missed by native extraction. Slides render to disk under the PDF lock;
    # OCR runs afterwards so other PDF work is not blocked behind it.
    rendered = []
    with tempfile.TemporaryDirectory(prefix="agentflow-slide-ocr-") as temp:
        with pdf_pages.open_pdf(pdf) as document:
            if len(document) != len(native):
                raise SlidePreparationError(
                    "Rendered slide count differs from the PowerPoint; refusing misaligned evidence"
                )
            for index in range(len(document)):
                page = document[index]
                dpi = max(1, min(150, int(72 * RENDER_WIDTH / max(page.get_size()))))
                image = Path(temp) / f"slide-{index + 1}.png"
                image.write_bytes(pdf_pages.render_png(page, dpi / 72))
                rendered.append((image, dpi))
        slides = [
            SlideEvidence(number=number, native_text=native[number - 1], ocr_text=_ocr_image(image, dpi))
            for number, (image, dpi) in enumerate(rendered, 1)
        ]
    manifest = DeckManifest(
        original_key=original_key,
        original_sha256=original_hash,
        pdf_sha256=hashlib.sha256(pdf).hexdigest(),
        slides=slides,
    )
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", manifest.model_dump_json())
        archive.writestr("slides.pdf", pdf)
    if len(pdf) + len(manifest.model_dump_json().encode("utf-8")) > MAX_DECK_BYTES:
        raise SlidePreparationError("Prepared slide assets exceed the extraction limit")
    payload = result.getvalue()
    if len(payload) > MAX_DECK_BYTES:
        raise SlidePreparationError("Prepared slide assets exceed the storage limit")
    return payload


async def prepare_slide_deck(
    tenant: str, original_key: str, original_sha256: str, *, file_path: str | None = None
) -> SlideDeck:
    """Explicit preparation operation, shared by ingestion workers and slide tools."""
    asset_key(original_key, original_sha256)
    if file_path is not None:

        def local_hash() -> str:
            with Path(file_path).open("rb") as original:
                return hashlib.file_digest(original, "sha256").hexdigest()

        if await asyncio.to_thread(local_hash) != original_sha256:
            raise ValueError("PowerPoint bytes do not match the retained original checksum")
    existing = await load_slide_deck(tenant, original_key, original_sha256)
    if existing is not None:
        return existing
    async with _single_flight(tenant, asset_key(original_key, original_sha256)), _render_slots:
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
                if Path(file_path).stat().st_size > MAX_DECK_BYTES:
                    raise SlidePreparationError("PowerPoint exceeds the rendering byte limit")
                payload = await asyncio.to_thread(Path(file_path).read_bytes)
            if hashlib.sha256(payload).hexdigest() != original_sha256:
                raise ValueError("PowerPoint bytes do not match the retained original checksum")
            render_payload = await await_cancellation_safe(
                asyncio.to_thread(prepare_render_package, payload, max_image_side=RENDER_WIDTH)
            )
            await asyncio.to_thread(source.write_bytes, render_payload)
            text, metadata = await read_powerpoint(str(source))
            if not 1 <= metadata["slide_count"] <= MAX_DECK_SLIDES:
                raise SlidePreparationError(f"Visual preparation supports 1–{MAX_DECK_SLIDES} slides")
            native = [text[start:end] for _, start, end in metadata["slide_spans"]]
            pdf_path = await _convert(source, directory)
            archive = await await_cancellation_safe(
                asyncio.to_thread(
                    _render_archive,
                    pdf_path,
                    native,
                    original_key,
                    original_sha256,
                )
            )
            await get_s3_service(tenant).upload_bytes_if_absent(
                archive, asset_key(original_key, original_sha256), content_type="application/zip"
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


def render_pages(pdf: bytes, numbers: list[int], *, crop: SlideCrop | None = None) -> list[bytes]:
    """Render 1-based PDF pages (a deck's rendered slides or a PDF file) at the slide viewing width."""
    from framework.utils import pdf_pages

    with pdf_pages.open_pdf(pdf) as document:
        if max(numbers) > len(document):
            raise ValueError("Requested page is outside the PDF")
        images = []
        for number in numbers:
            page = document[number - 1]
            width, height = page.get_size()
            region = (0.0, 0.0, width, height)
            if crop is not None:
                region = (crop.left * width, crop.top * height, crop.right * width, crop.bottom * height)
            scale = RENDER_WIDTH / max(region[2] - region[0], region[3] - region[1])
            images.append(pdf_pages.render_png(page, scale, clip=region))
        return images
