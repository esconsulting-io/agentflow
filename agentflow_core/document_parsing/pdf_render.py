"""Native PDF viewing geometry shared by slide and document views."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, model_validator

from agentflow_core.utils import pdf_pages

RENDER_WIDTH = 1600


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


def render_pages(pdf: bytes, numbers: list[int], *, crop: SlideCrop | None = None) -> list[bytes]:
    """Render 1-based PDF pages (a deck's rendered slides or a PDF file) at the slide viewing width."""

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
