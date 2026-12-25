"""Characterization of ``prepare_render_package``: what a render copy keeps, rewrites and refuses."""

from collections.abc import Callable
import io
import zipfile

from PIL import Image
from pptx import Presentation
from pptx.util import Inches
import pytest

from agentflow_core.document_parsing.pdf_render import RENDER_WIDTH
from agentflow_core.document_parsing.slide_errors import SlidePreparationError
from agentflow_core.knowledge.sources.slide_package import prepare_render_package

SLIDE_RELS = "ppt/slides/_rels/slide1.xml.rels"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"><rect width="20" height="20"/></svg>'


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (20, 20), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def _deck() -> bytes:
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_picture(io.BytesIO(_png()), 0, 0, width=Inches(2))
    out = io.BytesIO()
    deck.save(out)
    return out.getvalue()


def _rewrite(
    payload: bytes,
    *,
    edit: Callable[[str, bytes], bytes | None] | None = None,
    extra: dict[str, bytes] | None = None,
) -> bytes:
    """Copy a package, letting ``edit`` replace (or drop, by returning None) parts and appending ``extra`` parts."""
    result = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(payload)) as source, zipfile.ZipFile(result, "w") as output:
        for info in source.infolist():
            data = source.read(info.filename)
            if edit is not None:
                data = edit(info.filename, data)
            if data is not None:
                output.writestr(info.filename, data)
        for name, data in (extra or {}).items():
            output.writestr(name, data)
    return result.getvalue()


def _add_relationship(rels: bytes, xml: str) -> bytes:
    return rels.replace(b"</Relationships>", xml.encode() + b"</Relationships>")


def _prepare(payload: bytes) -> bytes:
    return prepare_render_package(payload, max_image_side=RENDER_WIDTH)


def test_a_png_only_deck_keeps_every_part_byte_for_byte():
    original = _deck()
    prepared = _prepare(original)
    with zipfile.ZipFile(io.BytesIO(original)) as before, zipfile.ZipFile(io.BytesIO(prepared)) as after:
        assert [info.filename for info in after.infolist()] == [info.filename for info in before.infolist()]
        for name in before.namelist():
            if not name.endswith(".rels") and name != "[Content_Types].xml":
                assert after.read(name) == before.read(name), name


def test_an_svg_image_is_renamed_rasterized_and_retargeted():
    def edit(name: str, data: bytes) -> bytes | None:
        if name == "ppt/media/image1.png":
            return None
        if name == SLIDE_RELS:
            return data.replace(b"image1.png", b"image1.svg")
        if name == "[Content_Types].xml":
            return data.replace(b"</Types>", b'<Default Extension="svg" ContentType="image/svg+xml"/></Types>')
        return data

    prepared = _prepare(_rewrite(_deck(), edit=edit, extra={"ppt/media/image1.svg": SVG}))
    with zipfile.ZipFile(io.BytesIO(prepared)) as package:
        assert "ppt/media/image1.svg" not in package.namelist()
        assert package.read("ppt/media/image1.svg.png").startswith(b"\x89PNG")
        assert b"image1.svg.png" in package.read(SLIDE_RELS)
        assert b'PartName="/ppt/media/image1.svg.png"' in package.read("[Content_Types].xml")


@pytest.mark.parametrize(
    ("relationship", "message"),
    [
        (
            '<Relationship Id="rIdX" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"'
            ' Target="https://example.test/a.png" TargetMode="External"/>',
            "externally linked resources are not loaded",
        ),
        (
            '<Relationship Id="rIdX" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/oleObject"'
            ' Target="../embeddings/oleObject1.bin"/>',
            "Embedded OLE objects are unsupported",
        ),
        (
            '<Relationship Id="rIdX" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"'
            ' Target="../media/missing.png"/>',
            "A slide image is missing from the package",
        ),
    ],
)
def test_relationships_that_cannot_render_offline_are_refused(relationship: str, message: str):
    def edit(name: str, data: bytes) -> bytes:
        return _add_relationship(data, relationship) if name == SLIDE_RELS else data

    with pytest.raises(SlidePreparationError, match=message):
        _prepare(_rewrite(_deck(), edit=edit))


def test_an_external_hyperlink_is_allowed():
    hyperlink = (
        '<Relationship Id="rIdX" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"'
        ' Target="https://example.test/" TargetMode="External"/>'
    )

    def edit(name: str, data: bytes) -> bytes:
        return _add_relationship(data, hyperlink) if name == SLIDE_RELS else data

    with zipfile.ZipFile(io.BytesIO(_prepare(_rewrite(_deck(), edit=edit)))) as package:
        assert b"https://example.test/" in package.read(SLIDE_RELS)


def test_a_vml_element_in_an_xml_part_is_refused():
    vml = b'<root xmlns:v="urn:schemas-microsoft-com:vml"><v:shape/></root>'
    with pytest.raises(SlidePreparationError, match="VML drawings are unsupported. Use embedded PNG images."):
        _prepare(_rewrite(_deck(), extra={"ppt/drawings/extra.xml": vml}))


def test_a_vml_drawing_content_type_is_refused():
    def edit(name: str, data: bytes) -> bytes:
        if name == "[Content_Types].xml":
            return data.replace(
                b"</Types>",
                b'<Override PartName="/ppt/drawings/vmlDrawing1.vml"'
                b' ContentType="application/vnd.openxmlformats-officedocument.vmlDrawing"/></Types>',
            )
        return data

    with pytest.raises(SlidePreparationError, match="VML drawings are unsupported. Replace them"):
        _prepare(_rewrite(_deck(), edit=edit, extra={"ppt/drawings/vmlDrawing1.vml": b"binary"}))


def test_an_invalid_xml_part_is_refused():
    with pytest.raises(SlidePreparationError, match="An XML package part is invalid"):
        _prepare(_rewrite(_deck(), extra={"ppt/extra.xml": b"<unclosed"}))


@pytest.mark.parametrize(
    "payload",
    [b"\x00not an image or xml", b"<html><body/></html>"],
    ids=["undecodable", "xml-but-not-svg"],
)
def test_an_image_that_is_neither_raster_nor_svg_is_refused(payload: bytes):
    def edit(name: str, data: bytes) -> bytes:
        return payload if name == "ppt/media/image1.png" else data

    with pytest.raises(SlidePreparationError, match="Unsupported embedded image format"):
        _prepare(_rewrite(_deck(), edit=edit))


def test_an_svg_with_a_doctype_is_refused_by_the_xml_reader():
    def edit(name: str, data: bytes) -> bytes:
        return b"<!DOCTYPE svg>" + SVG if name == "ppt/media/image1.png" else data

    with pytest.raises(SlidePreparationError, match="XML document declarations are unsupported"):
        _prepare(_rewrite(_deck(), edit=edit))


def test_a_rasterized_name_that_already_exists_is_refused():
    def edit(name: str, data: bytes) -> bytes:
        return SVG if name == "ppt/media/image1.png" else data

    with pytest.raises(SlidePreparationError, match="Conflicting slide image identities"):
        _prepare(_rewrite(_deck(), edit=edit, extra={"ppt/media/image1.png.png": _png()}))


def test_an_embedded_object_that_is_not_a_package_is_refused():
    with pytest.raises(SlidePreparationError, match="Unsupported embedded object"):
        _prepare(_rewrite(_deck(), extra={"ppt/embeddings/object1.bin": b"not a zip"}))


def test_embedded_packages_are_prepared_recursively_up_to_the_depth_limit():
    inner = _deck()
    nested_once = _rewrite(_deck(), extra={"ppt/embeddings/inner.pptx": inner})
    prepared = _prepare(nested_once)
    with zipfile.ZipFile(io.BytesIO(prepared)) as package:
        assert zipfile.is_zipfile(io.BytesIO(package.read("ppt/embeddings/inner.pptx")))

    too_deep = inner
    for _ in range(3):
        too_deep = _rewrite(_deck(), extra={"ppt/embeddings/inner.pptx": too_deep})
    with pytest.raises(SlidePreparationError, match="Nested Office assets exceed the supported depth"):
        _prepare(too_deep)
