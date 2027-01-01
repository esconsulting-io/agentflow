"""Regressions for website detection, tenant font resolution and embedding restrictions."""

from io import BytesIO
from unittest.mock import AsyncMock

from fontTools.fontBuilder import FontBuilder
from fontTools.pens.ttGlyphPen import TTGlyphPen
import pytest

from agentflow_core.first_party.brand import fonts, media


def _face(rights):
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder([".notdef", "A"])
    builder.setupCharacterMap({65: "A"})
    builder.setupGlyf({name: TTGlyphPen(None).glyph() for name in [".notdef", "A"]})
    builder.setupHorizontalMetrics(dict.fromkeys([".notdef", "A"], (600, 0)))
    builder.setupHorizontalHeader(ascent=800, descent=-200)
    builder.setupNameTable({"familyName": "Test Family", "styleName": "Regular"})
    builder.setupOS2(fsType=rights)
    builder.setupPost()
    out = BytesIO()
    builder.save(out)
    return out.getvalue()


def test_font_discovery_distinguishes_downloads_from_local_names():
    css = """body{font-family:Arial}
    @font-face{font-family:"Test Family";src:local("Test Family"),url('/regular.woff2') format("woff2")}
    @font-face{font-family: Test Family;src:url(/bold.ttf)}"""
    assert fonts.font_sources(css) == {"Test Family": ["/regular.woff2", "/bold.ttf"]}


@pytest.mark.asyncio
async def test_only_editable_uploaded_faces_reach_requested_family(monkeypatch):
    storage = AsyncMock()
    monkeypatch.setattr(fonts, "get_s3_service", lambda _tenant: storage)
    for data in (b"\x00\x01\x00\x00", _face(2), _face(4), _face(512)):
        with pytest.raises(ValueError, match="editable"):
            await media.save_upload("demo", "fonts", "unsafe.ttf", data)
    storage.upload_bytes.assert_not_awaited()
    data = _face(8)
    path = await media.save_upload("demo", "fonts", "arbitrary.ttf", data)
    key = fonts.PREFIX + path.split("/")[1]
    storage.list_files.return_value = [{"key": key}]
    monkeypatch.setattr(media, "get_s3_service", lambda _tenant: storage)
    assert await media.list_uploads("demo", limit=1) == [path]
    storage.download_bytes.return_value = data
    assert await fonts.faces("demo", ["Another"]) == []
    storage.download_bytes.assert_not_awaited()
    (face,) = await fonts.faces("demo", ["Test Family"])
    assert (face.family, face.weight, face.italic) == ("Test Family", 400, False)
    storage.download_bytes.assert_awaited_once_with(key, max_bytes=fonts.MAX_FONT)


@pytest.mark.asyncio
async def test_inline_brand_face_reaches_powerpoint_without_a_theme(monkeypatch):
    import base64
    from zipfile import ZipFile

    from agentflow_core.bundled.artifacts.deck import content

    monkeypatch.setattr(content, "get_tenant_id", lambda: "demo")
    face = fonts.Face(family="Test Family", weight=400, italic=False, data=base64.b64encode(_face(8)).decode())
    lookup = AsyncMock(return_value=[face])
    monkeypatch.setattr(fonts, "faces", lookup)
    shape = {"x": 0.1, "y": 0.2, "width": 0.7, "height": 0.2, "text": [{"text": "A", "fontFamily": "Test Family"}]}
    result = await content.render({"slides": [{"id": "a", "shapes": [shape]}]}, 1, view="powerpoint")
    lookup.assert_awaited_once_with("demo", ["Test Family"])
    with ZipFile(BytesIO(base64.b64decode(result["powerpoint"]))) as pptx:
        assert b'typeface="Test Family"' in pptx.read("ppt/presentation.xml")
