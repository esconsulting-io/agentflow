"""Office conversion sees pixels, never SVG resources that can resolve outside a deck."""

import hashlib
import io
from unittest.mock import AsyncMock, Mock
from xml.etree import ElementTree
import zipfile

from botocore.exceptions import ClientError
from PIL import Image
from pptx import Presentation
from pptx.util import Inches
import pytest

from agentflow_core.document_parsing.pdf_render import RENDER_WIDTH
from agentflow_core.document_parsing.slide_errors import SlidePreparationError
from agentflow_core.knowledge.sources import slide_deck
from agentflow_core.knowledge.sources.slide_package import prepare_render_package


def svg_deck(svg: bytes, *, declared_extension: str = "svg") -> bytes:
    thumbnail = io.BytesIO()
    Image.new("RGB", (20, 20), "white").save(thumbnail, format="PNG")
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_picture(io.BytesIO(thumbnail.getvalue()), 0, 0, width=Inches(2))
    original = io.BytesIO()
    deck.save(original)
    result = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(original.getvalue())) as source, zipfile.ZipFile(result, "w") as output:
        for part in source.infolist():
            name, data = part.filename, source.read(part.filename)
            if name == "ppt/media/image1.png":
                name, data = f"ppt/media/image1.{declared_extension}", svg
            elif name.endswith(".rels"):
                data = data.replace(b"image1.png", f"image1.{declared_extension}".encode())
            elif name == "[Content_Types].xml" and declared_extension == "svg":
                data = data.replace(b"</Types>", b'<Default Extension="svg" ContentType="image/svg+xml"/></Types>')
            output.writestr(name, data)
    return result.getvalue()


@pytest.mark.protected_behavior("security-0504")
@pytest.mark.parametrize("extension", ["svg", "png"])
def test_embedded_svg_is_rasterized_even_when_the_declared_type_is_png(extension):
    svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="40" height="20">'
        b'<defs><clipPath id="clip"><rect width="40" height="20"/></clipPath></defs>'
        b'<rect width="40" height="20" fill="red" clip-path="url(#clip)"/></svg>'
    )
    prepared = prepare_render_package(svg_deck(svg, declared_extension=extension), max_image_side=RENDER_WIDTH)
    with zipfile.ZipFile(io.BytesIO(prepared)) as package:
        assert f"ppt/media/image1.{extension}" not in package.namelist()
        image_name = f"ppt/media/image1.{extension}.png"
        image = package.read(image_name)
        assert image.startswith(b"\x89PNG")
        with Image.open(io.BytesIO(image)) as decoded:
            # The longer side renders at the slide render width; the aspect ratio is kept.
            assert decoded.size == (RENDER_WIDTH, RENDER_WIDTH // 2)
            assert decoded.getpixel((decoded.width // 2, decoded.height // 2))[:3] == (255, 0, 0)
        relationships = ElementTree.fromstring(package.read("ppt/slides/_rels/slide1.xml.rels"))
        assert any(item.get("Target") == "../media/" + image_name.rsplit("/", 1)[-1] for item in relationships)
        types = ElementTree.fromstring(package.read("[Content_Types].xml"))
        assert any(
            item.get("PartName") == "/" + image_name and item.get("ContentType") == "image/png" for item in types
        )
    # The rewritten package remains a readable deck, with an embedded raster image.
    loaded = Presentation(io.BytesIO(prepared))
    assert loaded.slides[0].shapes[0].image.content_type == "image/png"


@pytest.mark.protected_behavior("security-0506")
@pytest.mark.parametrize(
    "reference", ["file:///outside-deck/canary.png", "https://example.invalid/image.png", "../canary.png"]
)
async def test_svg_linked_resources_are_rejected_before_office_conversion(reference, monkeypatch):
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20">'
        f'<image href="{reference}" width="20" height="20"/></svg>'
    ).encode()
    payload = svg_deck(svg)
    key = "attachments/source.pptx"

    class SourceStore:
        async def download_bytes(self, requested, *, max_bytes):
            assert len(payload) < max_bytes
            if requested == key:
                return payload
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")

    monkeypatch.setattr(slide_deck, "get_s3_service", lambda _tenant: SourceStore())
    monkeypatch.setattr(slide_deck.shutil, "which", lambda _name: "/test/soffice")
    converter = AsyncMock(side_effect=AssertionError("Unprepared SVG reached Office conversion"))
    monkeypatch.setattr(slide_deck, "run_native_parser", converter)
    with pytest.raises(SlidePreparationError, match="linked resources are not loaded"):
        await slide_deck.prepare_slide_deck("review", key, hashlib.sha256(payload).hexdigest())
    converter.assert_not_awaited()


@pytest.mark.protected_behavior("security-0505")
@pytest.mark.parametrize(
    "body",
    [
        '<rect style="fill:url(https://example.invalid/image)"/>',
        '<rect fill="url(file:///outside-deck/canary.png)"/>',
        '<style>rect { fill: URL("../canary.png") }</style>',
        r'<style>rect { fill: u\72l("https://example.invalid/image") }</style>',
        '<style>@import "https://example.invalid/styles.css";</style>',
        "<style>@media all { rect { fill:url(https://example.invalid/image) } }</style>",
        "<rect style=\"fill:image-set('https://example.invalid/image' 1x)\"/>",
    ],
)
def test_svg_css_resources_are_rejected_before_rasterization(body, monkeypatch):
    renderer = Mock(side_effect=AssertionError("SVG resource reached rasterization"))
    monkeypatch.setattr("resvg_py.svg_to_bytes", renderer)
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20">{body}</svg>'.encode()

    with pytest.raises(SlidePreparationError, match="linked resources are not loaded"):
        prepare_render_package(svg_deck(svg), max_image_side=RENDER_WIDTH)

    renderer.assert_not_called()


@pytest.mark.protected_behavior("security-0503")
def test_binary_font_prefix_does_not_become_an_xml_document():
    svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20">'
        b'<rect width="20" height="20" fill="red"/></svg>'
    )
    original = svg_deck(svg)
    result = io.BytesIO()
    font = b"\x00<\xf1\x88not-an-xml-font-table"
    with zipfile.ZipFile(io.BytesIO(original)) as source, zipfile.ZipFile(result, "w") as output:
        for info in source.infolist():
            output.writestr(info, source.read(info.filename))
        output.writestr("ppt/fonts/font1.fntdata", font)
    prepared = prepare_render_package(result.getvalue(), max_image_side=RENDER_WIDTH)
    with zipfile.ZipFile(io.BytesIO(prepared)) as package:
        assert package.read("ppt/fonts/font1.fntdata") == font
        assert package.read("ppt/media/image1.svg.png").startswith(b"\x89PNG")
