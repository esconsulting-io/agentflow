import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.artifacts import authored_content as ARTIFACT
from agentflow_core.artifacts.authored_content import AuthoredArtifactContent
from agentflow_core.artifacts.generation_errors import AuthoredArtifactValidationError
from agentflow_core.bundled.tools.internal.preview_presentation import preview_presentation
from agentflow_core.exceptions import ToolError


async def test_gallery_serves_visual_only_references_with_sample_and_consecutive_pages():
    runtime = SimpleNamespace(conversation=SimpleNamespace(conversation_id="pilot"))
    gallery = await preview_presentation(reference="gallery", runtime=runtime)
    sheets = dict(zip(gallery["references"], gallery["images"], strict=True))
    assert set(sheets) == {"annual-report", "atrium", "brand-guidelines", "keynote-minimal", "night", "runway"}
    for key, sheet in sheets.items():
        assert base64.b64decode(sheet).startswith(b"\x89PNG")
        sample = await preview_presentation(reference=key, runtime=runtime)
        assert set(sample) == {"total", "pages", "images"}
        assert sample["pages"] == ([1, 5, 10, 14] if key == "night" else [1, 3, 4, 6])
        assert len(set(sample["images"])) == 4
        last = await preview_presentation(reference=key, start=sample["total"], runtime=runtime)
        assert last["images"] == [sample["images"][-1]]
    with pytest.raises(ToolError, match="Page outside presentation"):
        await preview_presentation(reference="night", start=15, runtime=runtime)


@pytest.mark.parametrize("src", ["file:///tmp/data", "https://example.com/img.png", "../logo.svg"])
async def test_external_figure_sources_never_resolve(src):
    with pytest.raises(AuthoredArtifactValidationError):
        await AuthoredArtifactContent("pilot").prepare(
            "deck", {"title": "Title", "document": {"slides": [{"id": "a", "image": {"src": src}}]}}
        )


async def test_agent_inspects_schema_revises_and_publishes_only_in_originating_conversation(monkeypatch):
    from types import SimpleNamespace

    from agentflow_core.artifacts.content_edits import JsonContentPatch
    from agentflow_core.bundled.artifacts.deck import content
    from agentflow_core.bundled.tools.internal.preview_presentation import preview_presentation

    cache = {}

    async def save(key, value, ex):
        assert ex > 0
        cache[key] = value

    client = SimpleNamespace(set=save, get=AsyncMock(side_effect=cache.get))
    monkeypatch.setattr(content, "get_shared_redis", AsyncMock(return_value=client))
    monkeypatch.setattr(content, "get_tenant_id", lambda: "one")
    runtime = SimpleNamespace(conversation=SimpleNamespace(conversation_id="demo"))
    schema = await preview_presentation(topic="Chart", runtime=runtime)
    fields = await preview_presentation(topic="Chart.highlight,Chart.axes,ShapePath", runtime=runtime)
    for field in ("highlight", "axes"):
        assert fields["schemas"]["Chart." + field] == schema["schema"]["properties"][field]
    assert fields["schemas"]["ShapePath"] == (await preview_presentation(topic="ShapePath", runtime=runtime))["schema"]
    with pytest.raises(ToolError, match="Chart.unknown"):
        await preview_presentation(topic="Chart.axes,Chart.unknown", runtime=runtime)
    doc = {"slides": [{"id": "first", "layout": "cover", "title": "Draft"}]}
    first = await preview_presentation(document=doc, runtime=runtime)
    patch = JsonContentPatch.model_validate(
        {"format": "json_patch", "operations": [{"op": "replace", "path": "/slides/0/title", "value": "Revised"}]}
    )
    second = await preview_presentation(preview_id=first["preview_id"], patch=patch, runtime=runtime)
    assert first["images"] != second["images"]

    def payload(result):
        return {"title": "Test", "document": {"preview_id": result["preview_id"]}}

    author = AuthoredArtifactContent("demo")
    saved = await author.prepare("deck", payload(first))
    assert saved["document"] == doc
    updated = await author.prepare("deck", payload(second), previous=saved)
    assert updated["document"]["slides"][0]["title"] == "Revised"
    with pytest.raises(AuthoredArtifactValidationError):
        await AuthoredArtifactContent("other").prepare("deck", payload(second))
    monkeypatch.setattr(content, "get_tenant_id", lambda: "two")
    with pytest.raises(AuthoredArtifactValidationError):
        await author.prepare("deck", payload(first))


async def test_uploaded_picture_is_rendered_and_missing_image_fails_before_publication(monkeypatch):
    from io import BytesIO

    from PIL import Image

    from agentflow_core.bundled.tools.internal import preview_presentation as tool

    file = "b842a293-b845-40f9-a808-790aba74158b"
    doc = {"slides": [{"id": "photo", "title": "Picture", "image": {"src": "file:" + file, "alt": "Test"}}]}
    monkeypatch.setattr(
        ARTIFACT,
        "search_attachment_files",
        AsyncMock(return_value=[{"file_id": file, "file_type": ".png", "original_name": "test.png"}]),
    )
    fetch = AsyncMock(return_value={})
    monkeypatch.setattr(tool, "fetch_image_bytes_concurrent", fetch)
    monkeypatch.setattr(tool, "save_preview", AsyncMock(return_value=None))
    with pytest.raises(AuthoredArtifactValidationError, match="Unavailable image"):
        await tool.preview(doc, "pilot", 1)
    buf = BytesIO()
    Image.new("RGB", (120, 90), "#11ff23").save(buf, format="PNG")
    fetch.return_value = {file: buf.getvalue()}
    from types import SimpleNamespace

    runtime = SimpleNamespace(conversation=SimpleNamespace(conversation_id="pilot"))
    inspected = await tool.preview_presentation(image_src="file:" + file, runtime=runtime)
    assert fetch.await_args.kwargs["conversation_id"] == "pilot"
    assert base64.b64decode(inspected["images"][0]) == buf.getvalue()
    icon = await tool.preview_presentation(topic="icon:activity", runtime=runtime)
    picture = {"src": "file:" + file, "alt": "Photo", "fit": "cover", "focus": {"x": 0.25, "y": 0.6}}
    doc["slides"][0] = {
        "id": "photo",
        "design": {"background": {"image": picture}},
        "shapes": [
            {
                "x": 0.15,
                "y": 0.45,
                "width": 0.32,
                "height": 0.33,
                "shape": {"name": "roundedRectangle", "fill": "accent1"},
                "layer": "back",
            },
            {"x": 0.2, "y": 0.4, "width": 0.22, "height": 0.39, "image": {**picture, "shape": "ellipse"}},
            {"x": 0.6, "y": 0.4, "width": 0.1, "height": 0.177, **icon},
        ],
    }
    result = await tool.preview(doc, "pilot", 1)
    image = Image.open(BytesIO(base64.b64decode(result["images"][0]))).convert("RGB")
    assert sum(1 for pixel in image.get_flattened_data() if pixel == (17, 255, 35)) > 1000


async def test_brand_image_import_scopes_download_and_upload(monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace

    from PIL import Image

    from agentflow_core.bundled.tools.internal import presentation_images as images
    from agentflow_core.exceptions import ToolError

    runtime = SimpleNamespace(
        identity=SimpleNamespace(tenant_id="tenant", agent_id="author", user_id="user"),
        conversation=SimpleNamespace(conversation_id="demo"),
    )
    buf = BytesIO()
    Image.new("RGB", (120, 90)).save(buf, format="PNG")
    fetch = AsyncMock(return_value=SimpleNamespace(body=buf.getvalue()))
    save = AsyncMock(return_value={"file_id": "b842a293-b845-40f9-a808-790aba74158b"})
    monkeypatch.setattr(
        images, "get_brand_profile", AsyncMock(return_value={"hero_image_url": "https://brand.example/header.png"})
    )
    monkeypatch.setattr(
        images, "get_brand_assets", AsyncMock(return_value={"favicon_url": "https://brand.example/favicon.png"})
    )
    monkeypatch.setattr(images, "fetch_text_with_safe_redirects", fetch)
    monkeypatch.setattr(images, "ingest_bytes", save)
    with pytest.raises(ToolError):
        await images.import_presentation_image("https://brand.example/other.png", runtime=runtime)
    fetch.assert_not_called()
    result = await images.import_presentation_image("favicon", runtime=runtime)
    assert result["src"] == "file:b842a293-b845-40f9-a808-790aba74158b"
    assert fetch.await_args.kwargs["allowed_netlocs"] == {"brand.example"}
    assert save.await_args.kwargs["conversation_id"] == "demo"
    assert save.await_args.kwargs["content_bytes"] == buf.getvalue()


async def test_unsupported_font_is_reported_and_aggregate_survives_preview():
    from agentflow_core.bundled.artifacts.deck.content import render
    from agentflow_core.bundled.tools.internal import preview_presentation as tool

    draft = {
        "document": {
            "design": {"fontScheme": {"heading": "Uninstalled Demo", "body": "Uninstalled Demo"}},
            "slides": [
                {
                    "id": "m",
                    "title": "Monthly total",
                    "blocks": [{"image": {"src": "artifact:art_m", "alt": "Total units"}}],
                }
            ],
        },
        "snapshots": {
            "art_m": {
                "type": "metric",
                "content": {
                    "label": "Units",
                    "aggregate": "sum",
                    "field": "n",
                    "dataset": {"rows": [{"n": 12}, {"n": 22}]},
                },
            }
        },
    }
    assert await tool.resolve_visuals(draft, "demo") == {}
    assert draft["document"]["slides"][0]["blocks"][0]["metric"]["value"] == 34
    result = await render(draft["document"], 1)
    assert result["font_substitutions"]["Uninstalled Demo"] == "Inter"


@pytest.mark.parametrize("kind", ["svg", "webp"])
def test_brand_artwork_preserves_transparency_and_proportions_in_slide_png(kind):
    from io import BytesIO

    from PIL import Image

    from agentflow_core.first_party.brand.media import prepare_image

    source = (
        b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 80 20"><rect width="40" height="20" fill="red"/></svg>'
    )
    if kind == "webp":
        picture = Image.new("RGBA", (80, 20))
        picture.paste("red", (0, 0, 40, 20))
        buf = BytesIO()
        picture.save(buf, format="WEBP", lossless=True)
        source = buf.getvalue()
    data, extension = prepare_image(source)
    with Image.open(BytesIO(data)) as rendered:
        assert (extension, rendered.format) == ("png", "PNG")
        assert rendered.width == 4 * rendered.height
        assert rendered.getpixel((2, 2)) == (255, 0, 0, 255)
        assert rendered.getpixel((rendered.width - 2, 2))[3] == 0


def test_brand_import_rejects_external_svg_before_rendering():
    from agentflow_core.first_party.brand.media import prepare_image

    with pytest.raises(ValueError, match="SVG images"):
        prepare_image(b'<svg xmlns="http://www.w3.org/2000/svg"><image href="https://other.example/image.jpg"/></svg>')


async def test_brand_reference_is_visual_only_scoped_and_paged(monkeypatch):
    from agentflow_core.first_party.brand import media
    from agentflow_core.mcp_result_view import mcp_result_images

    storage = AsyncMock()
    monkeypatch.setattr(media, "get_s3_service", {"tenant": storage, "other": AsyncMock()}.__getitem__)
    monkeypatch.setattr(
        media, "render_reference", AsyncMock(return_value=(b"visible pdf", {"total": 5, "fonts": ["Example"]}))
    )
    key = await media.save_upload("tenant", "presentations", "Sample.pptx", b"original with notes")
    stored = storage.upload_bytes.await_args.args[0]
    assert b"original" not in stored
    storage.list_files.return_value = [{"key": media._PREFIX + key}]
    storage.download_bytes.return_value = stored
    parser = AsyncMock(return_value=[b"last page"])
    monkeypatch.setattr(media, "run_native_parser_bytes", parser)
    with pytest.raises(ValueError, match="no longer available"):
        await media.reference_pages("other", key, 1)
    with pytest.raises(ValueError, match="Unknown brand image"):
        await media.read_upload("tenant", key)
    result = await media.reference_pages("tenant", key, 5)
    parser.assert_awaited_once_with("pdf_render", b"visible pdf", numbers=[5], crop=None)
    assert result["fonts"] == ["Example"] and "pdf" not in result
    images = mcp_result_images(result, tool_call_id="test", tool_name="preview_presentation")
    assert base64.b64decode(images[0]["data"]) == b"last page"

    parser.return_value = [b"page"] * 4
    sample = await media.reference_pages("tenant", key, None)
    assert sample["pages"] == [1, 2, 4, 5]
    storage.list_files.return_value = []
    with pytest.raises(ValueError, match="no longer available"):
        await media.reference_pages("tenant", key, None)


async def test_reference_style_excludes_hidden_slides_and_speaker_notes(tmp_path):
    from pptx import Presentation
    from pptx.dml.color import RGBColor

    from agentflow_core.document_parsing.native_parser import run_native_parser

    deck = Presentation()
    for name, color in [("Visible", "102030"), ("Hidden", "AABBCC")]:
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        run = slide.shapes.add_textbox(0, 0, 500000, 500000).text_frame.paragraphs[0].add_run()
        run.text = name
        run.font.name = name
        run.font.color.rgb = RGBColor.from_string(color)
        slide.notes_slide.notes_text_frame.text = "Private notes"
        if name == "Hidden":
            slide.element.set("show", "0")
    file = tmp_path / "sample.pptx"
    deck.save(str(file))
    assert await run_native_parser("pptx", str(file), reference_style=True) == {
        "total": 1,
        "fonts": ["Visible"],
        "layouts": [[{"kind": "rect", "box": [0.0, 0.0, 0.0547, 0.0729], "pt": []}]],
        "colors": ["102030"],
    }


async def test_contact_sheet_checks_overlapping_text_beyond_first_four_slides():
    runtime = SimpleNamespace(conversation=SimpleNamespace(conversation_id="review"))
    slides = [{"id": f"p{i}", "title": "Opening"} for i in range(4)]
    box = {"x": 0.1, "y": 0.1, "width": 0.35, "height": 0.2}
    slides.append({"id": "last", "shapes": [box, {**box, "text": "First"}, {**box, "text": "Second"}]})
    gallery = await preview_presentation(reference="gallery", runtime=runtime)
    key = gallery["references"][0]
    result = await preview_presentation(document={"slides": slides}, view="overview", compare_with=key, runtime=runtime)
    assert result["pages"][-1] == "last"
    assert result["image_order"] == ["draft", key]
    draft, reference = result["images"]
    assert draft != reference == gallery["images"][0]
    with pytest.raises(ToolError, match="gallery key"):
        await preview_presentation(
            document={"slides": slides}, view="overview", compare_with="../unknown", runtime=runtime
        )
    assert [c for c in result["checks"] if "overlaps" in c["message"]] == [
        {"slide": 5, "message": "slides.4.shapes.2 overlaps slides.4.shapes.1"}
    ]


async def test_preview_identifies_split_words_and_reports_measured_overflow_once():
    runtime = SimpleNamespace(conversation=SimpleNamespace(conversation_id="review"))
    label = {"x": 0.1, "y": 0.1, "width": 0.045, "height": 0.05, "text": "Disproportionate"}
    normal = {**label, "x": 0.3, "width": 0.16, "height": 0.3, "text": [{"text": "Normal words\nwrap normally"}]}
    rich = {**label, "x": 0.6, "height": 0.5, "text": [{"text": "Disproportionate", "bold": True}]}
    result = await preview_presentation(
        document={"slides": [{"id": "flow", "shapes": [label, normal, rich]}]}, runtime=runtime
    )
    checks = [item["message"] for item in result["checks"] if "slide" in item]
    assert "slides.0.shapes.0 wraps inside a word" in checks
    assert sum(msg.startswith("slides.0.shapes.0.text text overflow") and "px box" in msg for msg in checks) == 1
    assert "slides.0.shapes.2 wraps inside a word" in checks
    assert not any("shapes.1" in msg for msg in checks)
    assert not any(item.get("path") == "/slides/0/shapes/0/text" for item in result["checks"])


async def test_powerpoint_proof_uses_exported_bytes_not_the_svg_preview(monkeypatch):
    from io import BytesIO
    from zipfile import ZipFile

    from agentflow_core.bundled.tools.internal import preview_presentation as tool

    async def inspect(raw):
        with ZipFile(BytesIO(raw)) as pptx:
            assert b"Proof slide" in pptx.read("ppt/slides/slide1.xml")
        return b"pdf", {"total": 1}

    monkeypatch.setattr(tool, "render_reference", inspect)
    renderer = AsyncMock(return_value=[b"office pixels"])
    monkeypatch.setattr(tool, "run_native_parser_bytes", renderer)
    runtime = SimpleNamespace(conversation=SimpleNamespace(conversation_id="proof"))
    proof = await preview_presentation(
        document={"slides": [{"id": "a", "title": "Proof slide"}]}, view="powerpoint", runtime=runtime
    )
    assert list(map(base64.b64decode, proof["images"])) == [b"office pixels"]
    assert "powerpoint" not in proof
    slides = [{"id": "a", "title": "Proof slide", "hidden": True}, {"id": "b", "title": "Visible"}]
    proof = await preview_presentation(document={"slides": slides}, start=2, view="powerpoint", runtime=runtime)
    assert proof["pages"] == ["b"] and renderer.await_args.kwargs["numbers"] == [1]
    slides[0]["hidden"] = False
    with pytest.raises(ToolError, match="visible slide count"):
        await preview_presentation(document={"slides": slides}, view="powerpoint", runtime=runtime)


async def test_template_keeps_editable_layout_and_only_visible_artwork(monkeypatch):
    from io import BytesIO

    from PIL import Image
    from pptx import Presentation

    from agentflow_core.first_party.brand import media

    deck = Presentation()
    for name, color in [("public", "blue"), ("secret", "red")]:
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        image = BytesIO()
        Image.new("RGB", (20, 20), color).save(image, "PNG")
        slide.shapes.add_picture(image, 500000, 500000)
        slide.shapes.add_textbox(500000, 1000000, 4000000, 1200000).text = name
        slide.notes_slide.notes_text_frame.text = "Private notes"
        if name == "secret":
            slide.element.set("show", "0")
    buf = BytesIO()
    deck.save(buf)
    from agentflow_core.document_parsing.presentation_worker import run_presentation

    source = await run_presentation(json.dumps({"template": base64.b64encode(buf.getvalue()).decode()}).encode())
    assert len(source["slides"]) == len(source["artwork"]) == 1
    assert "public" in str(source) and "secret" not in str(source) and "Private notes" not in str(source)
    storage = AsyncMock()
    monkeypatch.setattr(media, "get_s3_service", lambda _tenant: storage)
    key = "templates/" + "0" * 64 + "-example.pptx"
    storage.list_files.return_value = [{"key": media._PREFIX + key}]
    storage.download_bytes.return_value = json.dumps({"template": source, "total": 1, "pdf": "AA=="}).encode()
    monkeypatch.setattr(media, "run_native_parser_bytes", AsyncMock(return_value=[b"slide"]))
    sample = await media.reference_pages("tenant", key, 1)
    assert "public" in str(sample["example"]) and "data:image" not in str(sample)
    (image_key,) = sample["artwork"].values()
    assert Image.open(BytesIO(await media.read_upload("tenant", image_key))).getpixel((0, 0)) == (0, 0, 255)
    with pytest.raises(ValueError):
        await media.read_upload("tenant", image_key.replace("templates/", "presentations/"))


async def test_programmatic_preview_only_uses_successful_results_in_the_active_conversation(monkeypatch):
    from agentflow_core.bundled.tools.internal import preview_presentation as tool

    runtime = SimpleNamespace(conversation=SimpleNamespace(conversation_id="here"))
    document = {"slides": [{"id": "intro", "title": "Introduction"}]}
    row = SimpleNamespace(
        artifact_type="code_execution_result", state={}, content={"status": "success", "result": document}
    )

    async def read(self, conversation_id, artifact_ids):
        return [row] if (conversation_id, artifact_ids) == ("here", ["art_local"]) else []

    monkeypatch.setattr(tool.connection, "get_database", AsyncMock())
    monkeypatch.setattr(tool.ArtifactReadStore, "get_artifacts_by_ids", read)
    monkeypatch.setattr(tool, "save_preview", AsyncMock(return_value=None))
    result = await preview_presentation(code_result_id="art_local", view="overview", runtime=runtime)
    assert result["pages"] == ["intro"]
    assert base64.b64decode(result["images"][0]).startswith(b"\x89PNG")
    with pytest.raises(ToolError, match="in this conversation"):
        await preview_presentation(code_result_id="art_elsewhere", runtime=runtime)
    row.content["status"] = "error"
    with pytest.raises(ToolError, match="successful"):
        await preview_presentation(code_result_id="art_local", runtime=runtime)
    row.content.update(status="success", result={"slides": []})
    with pytest.raises(ToolError, match="1 to 60 slides"):
        await preview_presentation(code_result_id="art_local", runtime=runtime)
