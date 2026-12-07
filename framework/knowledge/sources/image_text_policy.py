"""Image-text policies, the extraction error and pixel preparation for PDF images.

The sandboxed parser worker imports this module in every subprocess it starts, so it must stay free of the LLM,
service and budget imports that ``framework.knowledge.sources.image_text`` needs for transcription.
"""

from io import BytesIO
from typing import Annotated, Literal

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

# Distinct rendered image regions one PDF may send to the vision model. A finite total-file cap is checked during
# preflight, before any provider call; a 330-page guide with ~320 distinct regions fits. Stored policies keep the
# value they were created with.
DEFAULT_PDF_MAX_REGIONS = 512


class PdfPageImageTextConfig(BaseModel):
    """Persist the original whole-page policy for explicitly pinned indexes."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    version: Literal["pdf-page-v1"] = "pdf-page-v1"
    model: str = Field(min_length=1)
    max_pages: int = Field(default=64, ge=1, le=1000)


class PdfRegionImageTextConfig(BaseModel):
    """Bound provider work by distinct visible image regions, including overlays."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    version: Literal["pdf-region-v2", "pdf-region-v3"] = "pdf-region-v2"
    model: str = Field(min_length=1)
    max_regions: int = Field(default=DEFAULT_PDF_MAX_REGIONS, ge=1, le=1000)


class PdfTableRegionImageTextConfig(BaseModel):
    """Opt into table-aware transcription with an explicitly selected vision model."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    version: Literal["pdf-region-v4"] = "pdf-region-v4"
    model: str = Field(min_length=1)
    max_regions: int = Field(default=DEFAULT_PDF_MAX_REGIONS, ge=1, le=1000)


class PdfDetailRegionImageTextConfig(BaseModel):
    """Opt into source-preserving detail views under a distinct receipt identity."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    version: Literal["pdf-region-v5"] = "pdf-region-v5"
    model: str = Field(min_length=1)
    max_regions: int = Field(default=DEFAULT_PDF_MAX_REGIONS, ge=1, le=1000)
    representation: Literal["pixel-repeat-detail-v1"] = "pixel-repeat-detail-v1"


ImageTextConfig = Annotated[
    PdfPageImageTextConfig | PdfRegionImageTextConfig | PdfTableRegionImageTextConfig | PdfDetailRegionImageTextConfig,
    Field(discriminator="version"),
]


class ImageTextExtractionError(ValueError):
    """An image-bearing source could not be completely transcribed."""


def detail_image_views(image: bytes) -> list[bytes]:
    """Keep complete pixels and add overlapping views without altering masks or colors."""

    def png_bytes(view: Image.Image) -> bytes:
        buffer = BytesIO()
        view.save(buffer, format="PNG")
        return buffer.getvalue()

    try:
        with Image.open(BytesIO(image)) as source:
            if source.format != "PNG" or max(source.size) > 3072 or source.width * source.height > 4_000_000:
                raise ImageTextExtractionError("The PDF image exceeds the detail processing bounds")
            source.load()
            complete = source
            if max(source.size) < 1568:
                complete = source.resize((source.width * 2, source.height * 2), Image.Resampling.NEAREST)
            try:
                views = [image if complete is source else png_bytes(complete)]
                if complete.width / complete.height > 4:
                    midpoint = complete.width // 2
                    for bbox in (
                        (0, 0, midpoint + 64, complete.height),
                        (midpoint - 64, 0, complete.width, complete.height),
                    ):
                        with complete.crop(bbox) as detail:
                            views.append(png_bytes(detail))
                return views
            finally:
                if complete is not source:
                    complete.close()
    except (OSError, Image.DecompressionBombError) as exc:
        raise ImageTextExtractionError("The PDF image could not be prepared") from exc
