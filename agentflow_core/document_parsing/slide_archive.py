"""Local slide archive format, PDF rendering and OCR. No storage or provider calls."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
from pathlib import Path
import shutil
import subprocess
import tempfile
import zipfile

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from agentflow_core.document_parsing.parser_transport import SLIDE_DECODE_HEADER_BYTES
from agentflow_core.document_parsing.pdf_render import RENDER_WIDTH
from agentflow_core.document_parsing.slide_errors import SlidePreparationError
from agentflow_core.utils import pdf_pages

MAX_DECK_BYTES = 128 * 1024 * 1024
MAX_DECK_SLIDES = 200


class SlideAssetError(ValueError):
    """A retained slide archive failed an explicit identity or format invariant."""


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


def _read_archive(payload: bytes, original_key: str, original_sha256: str) -> SlideDeck:
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            members = archive.namelist()
            if len(members) != 2 or set(members) != {"manifest.json", "slides.pdf"}:
                raise SlideAssetError("Slide asset archive has invalid members")
            if sum(info.file_size for info in archive.infolist()) > MAX_DECK_BYTES:
                raise SlideAssetError("Slide asset archive exceeds the extraction limit")
            manifest = DeckManifest.model_validate_json(archive.read("manifest.json"))
            pdf = archive.read("slides.pdf")
    except zipfile.BadZipFile as exc:
        raise SlideAssetError("Slide asset archive is corrupt. Rebuild or re-upload this deck.") from exc
    if (
        manifest.original_key != original_key
        or manifest.original_sha256 != original_sha256
        or manifest.pdf_sha256 != hashlib.sha256(pdf).hexdigest()
    ):
        raise SlideAssetError("Slide assets do not match their original or rendered checksum")
    if [s.number for s in manifest.slides] != list(range(1, len(manifest.slides) + 1)):
        raise SlideAssetError("Slide assets have inconsistent physical slide numbers")
    return SlideDeck(manifest, pdf, hashlib.sha256(payload).hexdigest())


def decode_archive_payload(payload: bytes, *, original_key: str, original_sha256: str) -> bytes:
    """Decode in the worker; avoid base64 shrinking the existing 128 MiB archive contract."""
    deck = _read_archive(payload, original_key, original_sha256)
    manifest = deck.manifest.model_dump_json().encode("utf-8")
    if len(manifest) + len(deck.pdf) > MAX_DECK_BYTES:
        raise SlideAssetError("Slide asset archive exceeds the extraction limit")
    return len(manifest).to_bytes(8, "big") + bytes.fromhex(deck.checksum) + manifest + deck.pdf


def decoded_slide_deck(payload: bytes) -> SlideDeck:
    """Read the checksum-verified worker envelope; ZIP decompression never runs in the host."""
    manifest_size = int.from_bytes(payload[:8], "big")
    boundary = SLIDE_DECODE_HEADER_BYTES + manifest_size
    if manifest_size <= 0 or not SLIDE_DECODE_HEADER_BYTES < boundary < len(payload):
        raise ValueError("Slide parser returned invalid decoded evidence")
    manifest = DeckManifest.model_validate_json(payload[SLIDE_DECODE_HEADER_BYTES:boundary])
    pdf = payload[boundary:]
    if manifest.pdf_sha256 != hashlib.sha256(pdf).hexdigest():
        raise ValueError("Slide parser returned inconsistent decoded evidence")
    return SlideDeck(manifest, pdf, payload[8:SLIDE_DECODE_HEADER_BYTES].hex())


def _ocr_image(image: Path, dpi: int, *, executable: str | None = None) -> str:
    """Local Tesseract OCR of one rendered slide; it makes no provider request."""
    if executable is None:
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


def _render_archive(
    pdf_path: Path, native: list[str], original_key: str, original_hash: str, *, ocr_executable: str | None = None
) -> bytes:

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
            SlideEvidence(
                number=number,
                native_text=native[number - 1],
                ocr_text=_ocr_image(image, dpi, executable=ocr_executable),
            )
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
