"""Tests for framework.attachments.docx_export — markdown to DOCX conversion."""

import io

from docx import Document
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.shared import Inches
import pytest

from agentflow_core.attachments import markdown_render
from agentflow_core.attachments.docx_export import markdown_to_docx

pytestmark = pytest.mark.asyncio


# A real 10x10 red PNG (generated via Pillow). python-docx reads image
# dimensions through Pillow on insert, so the bytes have to be a valid PNG —
# a hand-typed minimal PNG won't survive Pillow's parser.
_PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d494844520000000a0000000a0802000000025058ea0000001349444154789c63fccf800f30e1956518a9d200412c011379edba260000000049454e44ae426082"
)


def _load_docx(docx_bytes: bytes) -> Document:
    """Load a Document from bytes for inspection."""
    return Document(io.BytesIO(docx_bytes))


def _all_text(doc: Document) -> str:
    """Extract all paragraph text from a Document."""
    return "\n".join(p.text for p in doc.paragraphs)


def _embedded_image_count(doc: Document) -> int:
    """Count inline picture references in the document body."""
    return len(doc.inline_shapes)


def _hyperlink_targets(doc: Document) -> list[str]:
    """Return external hyperlink targets registered in the DOCX package."""
    return [rel.target_ref for rel in doc.part.rels.values() if rel.reltype == RT.HYPERLINK]


@pytest.fixture
def stub_attachment_fetch(monkeypatch):
    """Replace the S3-backed fetcher with an in-memory map keyed by file_id.

    Tests register PNG bytes by setting ``store[file_id] = b"..."``. Lookups
    for unknown ids raise ``FileNotFoundError`` to mirror the production
    behavior the docx exporter handles as a soft-failure (placeholder render).
    """
    store: dict[str, bytes] = {}

    async def _fake_fetch(file_id: str, tenant: str | None = None) -> bytes:
        if file_id not in store:
            raise FileNotFoundError(file_id)
        return store[file_id]

    async def _metadata(file_id, tenant=None):
        return {"conversation_id": "test-conversation", "file_size": len(store.get(file_id, b""))}

    monkeypatch.setattr(markdown_render, "get_attachment_metadata", _metadata)
    monkeypatch.setattr(markdown_render, "fetch_attachment_bytes", _fake_fetch)
    return store


@pytest.fixture
def capture_attachment_fetch_tenant(monkeypatch):
    """Stub fetcher that records the tenant arg for each call.

    Used to assert ``markdown_to_docx`` actually threads its ``tenant``
    keyword down to ``fetch_attachment_bytes`` instead of relying on the
    implicit ContextVar fallback (which is unset in the web-request flow).
    """
    store: dict[str, bytes] = {}
    seen_tenants: list[str | None] = []

    async def _fake_fetch(file_id: str, tenant: str | None = None) -> bytes:
        seen_tenants.append(tenant)
        if file_id not in store:
            raise FileNotFoundError(file_id)
        return store[file_id]

    async def _metadata(file_id, tenant=None):
        return {"conversation_id": "test-conversation", "file_size": len(store.get(file_id, b""))}

    monkeypatch.setattr(markdown_render, "get_attachment_metadata", _metadata)
    monkeypatch.setattr(markdown_render, "fetch_attachment_bytes", _fake_fetch)
    return store, seen_tenants


class TestMarkdownToDocx:
    async def test_title_appears_as_heading(self, stub_attachment_fetch):
        doc = _load_docx(await markdown_to_docx("Content here", title="My Report", conversation_id="test-conversation"))
        assert doc.paragraphs[0].text == "My Report"
        assert doc.paragraphs[0].style.name in ("Title", "Heading 0")

    async def test_no_title_skips_heading(self, stub_attachment_fetch):
        doc = _load_docx(await markdown_to_docx("Just content", conversation_id="test-conversation"))
        assert doc.paragraphs[0].text == "Just content"

    async def test_headings_mapped_to_levels(self, stub_attachment_fetch):
        md = "# H1\n\n## H2\n\n### H3"
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        headings = [p for p in doc.paragraphs if p.style.name.startswith("Heading")]
        assert len(headings) == 3
        assert headings[0].text == "H1"
        assert headings[1].text == "H2"
        assert headings[2].text == "H3"

    async def test_paragraphs(self, stub_attachment_fetch):
        md = "First paragraph.\n\nSecond paragraph."
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        text = _all_text(doc)
        assert "First paragraph." in text
        assert "Second paragraph." in text

    async def test_bold_text(self, stub_attachment_fetch):
        doc = _load_docx(await markdown_to_docx("This is **bold** text.", conversation_id="test-conversation"))
        runs = [r for p in doc.paragraphs for r in p.runs]
        bold_runs = [r for r in runs if r.bold]
        assert any("bold" in r.text for r in bold_runs)

    async def test_italic_text(self, stub_attachment_fetch):
        doc = _load_docx(await markdown_to_docx("This is *italic* text.", conversation_id="test-conversation"))
        runs = [r for p in doc.paragraphs for r in p.runs]
        italic_runs = [r for r in runs if r.italic]
        assert any("italic" in r.text for r in italic_runs)

    async def test_inline_code(self, stub_attachment_fetch):
        doc = _load_docx(
            await markdown_to_docx(
                "Use `pip  install` to install.\n\n- Run `echo  東京`.", conversation_id="test-conversation"
            )
        )
        runs = [r for p in doc.paragraphs for r in p.runs]
        code_runs = [r for r in runs if r.font.name == "Courier New"]
        assert [r.text for r in code_runs] == ["pip  install", "echo  東京"]

    async def test_code_block(self, stub_attachment_fetch):
        code = 'def check():\n    label = "Café, Québec — 東京"\n\n    return  0.75\n'
        md = f"```python\n{code}```"
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        runs = [r for p in doc.paragraphs for r in p.runs]
        code_runs = [r for r in runs if r.font.name == "Courier New"]
        assert [r.text for r in code_runs] == [code]

    async def test_unordered_list_uses_bullet_style(self, stub_attachment_fetch):
        md = "- Item one\n- Item two\n- Item three"
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        list_paras = [p for p in doc.paragraphs if "List Bullet" in (p.style.name or "")]
        assert len(list_paras) == 3
        assert list_paras[0].text == "Item one"

    @pytest.mark.parametrize(("start", "nested_start"), [(7, 3), (0, 5)])
    async def test_ordered_lists_preserve_starts_nesting_and_independent_restarts(
        self, stub_attachment_fetch, start, nested_start
    ):
        md = (
            f"{start}. First\n{start + 1}. Second\n\n"
            f"   {nested_start}. Nested first\n   {nested_start + 1}. Nested second\n\n"
            f"{start + 2}. Third\n\n## Another list\n\n1. Restart first\n2. Restart second\n\n"
            "- Preserve Unicode.\n- Finish review."
        )
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        numbered = [p for p in doc.paragraphs if "List Number" in p.style.name]
        assert [(p.text, p.style.name) for p in numbered] == [
            ("First", "List Number"),
            ("Second", "List Number"),
            ("Nested first", "List Number 2"),
            ("Nested second", "List Number 2"),
            ("Third", "List Number"),
            ("Restart first", "List Number"),
            ("Restart second", "List Number"),
        ]
        numbering = doc.part.numbering_part.element
        num_ids = []
        starts = []
        for paragraph in numbered:
            num_pr = paragraph._p.pPr.numPr
            assert num_pr is not None, "Exported list items need explicit numbering, not only a paragraph style"
            assert num_pr.ilvl.val == 0
            num_id = num_pr.numId.val
            num_ids.append(num_id)
            definition = numbering.num_having_numId(num_id)
            starts.append(int(definition.xpath('./w:lvlOverride[@w:ilvl="0"]/w:startOverride/@w:val')[0]))
        outer, nested, restarted = num_ids[0], num_ids[2], num_ids[5]
        assert len({outer, nested, restarted}) == 3
        assert num_ids == [outer, outer, nested, nested, outer, restarted, restarted]
        assert starts == [start, start, nested_start, nested_start, start, 1, 1]
        assert [(p.text, p.style.name) for p in doc.paragraphs if "List Bullet" in p.style.name] == [
            ("Preserve Unicode.", "List Bullet"),
            ("Finish review.", "List Bullet"),
        ]

    async def test_table_created(self, stub_attachment_fetch):
        md = "| A | B |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |"
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        assert len(doc.tables) == 1
        table = doc.tables[0]
        assert len(table.rows) == 3  # header + 2 data rows
        assert len(table.columns) == 2
        assert table.rows[0].cells[0].text == "A"
        assert table.rows[1].cells[0].text == "1"

    async def test_empty_table_skipped(self, stub_attachment_fetch):
        doc = _load_docx(await markdown_to_docx("Just text, no table.", conversation_id="test-conversation"))
        assert len(doc.tables) == 0

    async def test_blockquote(self, stub_attachment_fetch):
        md = "> This is a quote"
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        quote_paras = [p for p in doc.paragraphs if p.style.name == "Quote"]
        assert len(quote_paras) == 1
        assert "This is a quote" in quote_paras[0].text

    async def test_horizontal_rule(self, stub_attachment_fetch):
        md = "Before\n\n---\n\nAfter"
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        text = _all_text(doc)
        assert "___" in text  # rendered as underscores

    async def test_link_text_preserved(self, stub_attachment_fetch):
        md = "Visit [example](https://example.com) for details."
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        text = _all_text(doc)
        assert "example" in text
        assert _hyperlink_targets(doc) == ["https://example.com"]
        paragraph_xml = doc.paragraphs[0]._p.xml
        assert 'w:color w:val="0563C1"' in paragraph_xml
        assert 'w:u w:val="single"' in paragraph_xml

    async def test_list_link_is_clickable_and_styled(self, stub_attachment_fetch):
        md = "- Read [the filing](https://example.com/filing)"
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))

        assert _hyperlink_targets(doc) == ["https://example.com/filing"]
        assert "the filing" in _all_text(doc)
        paragraph_xml = doc.paragraphs[0]._p.xml
        assert 'w:color w:val="0563C1"' in paragraph_xml
        assert 'w:u w:val="single"' in paragraph_xml

    @pytest.mark.parametrize("tag", ["ul", "ol"])
    async def test_nested_list_preserves_text_order_without_numbering_continuation_text(
        self, stub_attachment_fetch, tag
    ):
        md = f"<{tag}><li>Before<{tag}><li>Child</li></{tag}>After</li></{tag}>"
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))

        paragraphs = [p for p in doc.paragraphs if p.text.strip()]
        assert [p.text for p in paragraphs] == ["Before", "Child", "After"]
        marker_style = "List Number" if tag == "ol" else "List Bullet"
        assert [p.style.name for p in paragraphs] == [marker_style, f"{marker_style} 2", "List Continue"]

    async def test_chart_block_without_file_id_renders_placeholder(self, stub_attachment_fetch):
        md = 'Before chart.\n\n```chart\n{"type":"bar","series":[{"data":[1,2]}]}\n```\n\nAfter chart.'
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        text = _all_text(doc)
        assert "Before chart." in text
        assert "After chart." in text
        # JSON content must not leak into the document.
        assert "series" not in text
        # Visible placeholder so the user knows a chart belongs here.
        assert "Chart preview not available" in text
        # No image is embedded when there's no file_id to fetch.
        assert _embedded_image_count(doc) == 0

    @pytest.mark.parametrize("fence", ["```", "~~~", "````"])
    async def test_chart_block_with_file_id_embeds_picture_but_preserves_literal_examples(
        self, stub_attachment_fetch, fence
    ):
        stub_attachment_fetch["abc-123"] = _PNG_BYTES
        example = '```chart\n{"type":"bar","series":[]}\n```'
        md = (
            f"Header.\n\n`````markdown\n{example}\n`````\n\n{fence}chart\n"
            '{"type":"bar","series":[{"data":[1]}],"_rendered_png_file_id":"abc-123"}'
            f"\n{fence}\n\nFooter."
        )
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        text = _all_text(doc)
        assert "Header." in text
        assert "Footer." in text
        assert example in text
        # Placeholder must NOT appear when the chart was embedded.
        assert "Chart preview not available" not in text
        assert _embedded_image_count(doc) == 1
        # Width should be the configured default (6 inches).
        shape = doc.inline_shapes[0]
        assert shape.width == Inches(6.0)

    async def test_chart_block_with_unknown_file_id_renders_placeholder(self, stub_attachment_fetch):
        # The store is empty — fetcher raises FileNotFoundError.
        md = '```chart\n{"type":"bar","series":[],"_rendered_png_file_id":"never-uploaded"}\n```'
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        text = _all_text(doc)
        assert "Chart preview not available" in text
        assert _embedded_image_count(doc) == 0

    async def test_chart_block_with_invalid_json_renders_placeholder(self, stub_attachment_fetch):
        md = "```chart\nthis is not valid json\n```"
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        text = _all_text(doc)
        assert "Chart preview not available" in text
        assert _embedded_image_count(doc) == 0

    async def test_multiple_charts_resolve_independently(self, stub_attachment_fetch):
        stub_attachment_fetch["fid-A"] = _PNG_BYTES
        # fid-B intentionally omitted.
        md = (
            '```chart\n{"type":"bar","_rendered_png_file_id":"fid-A"}\n```\n\n'
            "Middle.\n\n"
            '```chart\n{"type":"line","_rendered_png_file_id":"fid-B"}\n```'
        )
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        text = _all_text(doc)
        assert "Middle." in text
        assert "Chart preview not available" in text
        # Only the chart with a known file_id is embedded.
        assert _embedded_image_count(doc) == 1

    async def test_img_with_attachment_uri_embeds_picture(self, stub_attachment_fetch):
        stub_attachment_fetch["img-1"] = _PNG_BYTES
        md = "Some text.\n\n![alt](attachment://img-1)\n\nMore text."
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        text = _all_text(doc)
        assert "Some text." in text
        assert "More text." in text
        assert _embedded_image_count(doc) == 1

    async def test_img_with_external_url_is_skipped(self, stub_attachment_fetch):
        md = "Before.\n\n![alt](https://example.com/chart.png)\n\nAfter."
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        text = _all_text(doc)
        assert "Before." in text
        assert "After." in text
        # External URL must not be fetched server-side, so no embed.
        assert _embedded_image_count(doc) == 0

    async def test_img_with_unknown_attachment_id_is_skipped(self, stub_attachment_fetch):
        md = "![alt](attachment://does-not-exist)"
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        # Fetcher raises FileNotFoundError → soft failure → no embed, no exception.
        assert _embedded_image_count(doc) == 0

    async def test_empty_input(self, stub_attachment_fetch):
        result = await markdown_to_docx("", conversation_id="test-conversation")
        assert isinstance(result, bytes)
        doc = _load_docx(result)
        assert (len(doc.paragraphs), len(doc.tables), _embedded_image_count(doc)) == (0, 0, 0)

    async def test_complex_document(self, stub_attachment_fetch):
        stub_attachment_fetch["chart-q2"] = _PNG_BYTES
        md = """# Report Title

## Executive Summary

Revenue grew **14%** to $2.1M in Q2.

## Key Metrics

| Metric | Q1 | Q2 |
|--------|----|----|
| Revenue | $1.8M | $2.1M |
| Churn | 3.2% | 2.8% |

## Trend

```chart
{"type":"line","series":[{"data":[1,2,3]}],"_rendered_png_file_id":"chart-q2"}
```

## Recommendations

1. Expand into APAC
2. Hire 3 more AEs
3. Launch *self-serve* onboarding

> Note: all numbers are preliminary.

---

For questions, contact the team.
"""
        doc = _load_docx(await markdown_to_docx(md, title="Q2 Performance", conversation_id="test-conversation"))
        # Title heading
        assert doc.paragraphs[0].text == "Q2 Performance"
        # Has table
        assert len(doc.tables) == 1
        # Has list items
        list_paras = [p for p in doc.paragraphs if "List Number" in (p.style.name or "")]
        assert len(list_paras) == 3
        # Has blockquote
        quote_paras = [p for p in doc.paragraphs if p.style.name == "Quote"]
        assert len(quote_paras) >= 1
        # Has chart picture
        assert _embedded_image_count(doc) == 1


class TestMarkdownToDocxTenantThreading:
    """The DOCX endpoint runs in a web request whose tenant lives in
    ``framework.database.CURRENT_TENANT`` — a different ContextVar
    from ``framework.context.tool_context.current_tenant_id`` that
    ``fetch_attachment_bytes``'s implicit fallback reads. Verify the explicit
    ``tenant=`` parameter is threaded all the way through so chart embedding
    works in the web-request path (which is the only path that calls this).
    """

    async def test_tenant_kwarg_forwarded_to_fetcher(self, capture_attachment_fetch_tenant):
        store, seen_tenants = capture_attachment_fetch_tenant
        store["chart-1"] = _PNG_BYTES
        md = '```chart\n{"type":"bar","_rendered_png_file_id":"chart-1"}\n```'

        doc = _load_docx(await markdown_to_docx(md, tenant="acme", conversation_id="test-conversation"))

        assert seen_tenants == ["acme"]
        assert _embedded_image_count(doc) == 1

    async def test_web_request_path_embeds_chart(self, capture_attachment_fetch_tenant):
        """Simulate the production DOCX endpoint flow.

        The web-request middleware sets ``_current_tenant`` (database scope)
        but NOT ``current_tenant_id`` (tool-execution scope). Before the fix,
        ``fetch_attachment_bytes``'s fallback read the wrong ContextVar and
        raised ``ValueError("tenant is required ...")``, the exporter caught
        nothing (it only suppresses ``FileNotFoundError``), and the request
        500'd. Now the endpoint passes ``tenant=`` explicitly and the chart
        embeds end-to-end.
        """
        from agentflow_core.context.tool_context import clear_context, get_tenant_id
        from agentflow_core.database.connection import set_current_tenant

        # Match what the web-request middleware does on a real DOCX download:
        # ``_current_tenant`` is set, ``current_tenant_id`` is not.
        clear_context()
        set_current_tenant("acme")
        assert get_tenant_id() is None  # confirms the tool-context tenant is unset

        store, seen_tenants = capture_attachment_fetch_tenant
        store["chart-web"] = _PNG_BYTES
        md = (
            "Quarterly view.\n\n"
            '```chart\n{"type":"bar","series":[{"data":[1]}],'
            '"_rendered_png_file_id":"chart-web"}\n```\n\nDone.'
        )

        try:
            # Endpoint passes the tenant from ``current_user.tenant_name``.
            doc = _load_docx(await markdown_to_docx(md, title="Q2", tenant="acme", conversation_id="test-conversation"))
        finally:
            # Cleanup so context bleed does not affect later tests in the module.
            set_current_tenant(None)

        assert seen_tenants == ["acme"]
        text = _all_text(doc)
        assert "Chart preview not available" not in text
        assert _embedded_image_count(doc) == 1


class TestExportHardeningRegression:
    """Regression coverage for the markdown/docx export hardening set.

    Each test fails on pristine es/main, where the byte-level image guards,
    the bounded ``_FILE_ID_RE``, and the truncated-PNG soft-fail did not exist.
    """

    async def test_truncated_png_soft_fails_to_image_placeholder(self, stub_attachment_fetch):
        # Valid PNG signature + IHDR, then truncated — python-docx raises
        # UnexpectedEndOfFileError. Pristine es/main had no _add_picture_if_supported
        # guard, so this propagated and 500'd the whole export.
        truncated = _PNG_BYTES[:24]
        stub_attachment_fetch["trunc-1"] = truncated
        md = "Before.\n\n![alt](attachment://trunc-1)\n\nAfter."
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        text = _all_text(doc)
        assert markdown_render.IMAGE_PLACEHOLDER_TEXT in text
        assert "Before." in text
        assert "After." in text
        assert _embedded_image_count(doc) == 0

    async def test_non_image_payload_is_not_embedded(self, stub_attachment_fetch):
        stub_attachment_fetch["evil-1"] = b"%PDF-1.7 not an image at all"
        md = "Before.\n\n![alt](attachment://evil-1)\n\nAfter."
        doc = _load_docx(await markdown_to_docx(md, conversation_id=None))
        assert _embedded_image_count(doc) == 0
        assert markdown_render.IMAGE_PLACEHOLDER_TEXT in _all_text(doc)

    async def test_oversize_image_is_not_embedded(self, stub_attachment_fetch, monkeypatch):
        monkeypatch.setattr(markdown_render, "MAX_EMBEDDED_IMAGE_BYTES", 8)
        stub_attachment_fetch["big-1"] = _PNG_BYTES  # > 8 bytes
        md = "![alt](attachment://big-1)"
        doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
        assert _embedded_image_count(doc) == 0

    async def test_is_supported_image_bytes_allowlist(self):
        assert markdown_render._is_supported_image_bytes(_PNG_BYTES) is True
        assert markdown_render._is_supported_image_bytes(b"\xff\xd8\xff\xe0jpeg") is True
        assert markdown_render._is_supported_image_bytes(b"GIF89a....") is True
        assert markdown_render._is_supported_image_bytes(b"RIFF\x00\x00\x00\x00WEBP") is True
        assert markdown_render._is_supported_image_bytes(b"<svg>nope</svg>") is False
        assert markdown_render._is_supported_image_bytes(b"") is False

    async def test_validate_file_id_rejects_malformed_values(self):
        assert markdown_render._validate_file_id("att_abc-123") == "att_abc-123"
        assert markdown_render._validate_file_id("  att_abc-123  ") is None
        assert markdown_render._validate_file_id("../../etc/passwd") is None
        assert markdown_render._validate_file_id("a" * 200) is None
        assert markdown_render._validate_file_id("") is None
        assert markdown_render._validate_file_id(None) is None

    async def test_attachment_from_other_conversation_is_not_embedded(self, stub_attachment_fetch, monkeypatch):
        # IDOR guard: a report in conv_A references an attachment owned by
        # conv_B. Pristine es/main fetched it regardless (no conversation
        # boundary), leaking cross-conversation attachment bytes into exports.
        stub_attachment_fetch["foreign-1"] = _PNG_BYTES

        async def _fake_metadata(file_id: str, tenant: str | None = None) -> dict:
            return {"file_id": file_id, "conversation_id": "conv_B", "file_size": len(_PNG_BYTES)}

        monkeypatch.setattr(markdown_render, "get_attachment_metadata", _fake_metadata)
        md = "Before.\n\n![alt](attachment://foreign-1)\n\nAfter."
        doc = _load_docx(await markdown_to_docx(md, conversation_id="conv_A"))
        assert _embedded_image_count(doc) == 0
        assert markdown_render.IMAGE_PLACEHOLDER_TEXT in _all_text(doc)

    async def test_attachment_from_same_conversation_embeds(self, stub_attachment_fetch, monkeypatch):
        stub_attachment_fetch["own-1"] = _PNG_BYTES

        async def _fake_metadata(file_id: str, tenant: str | None = None) -> dict:
            return {"file_id": file_id, "conversation_id": "conv_A", "file_size": len(_PNG_BYTES)}

        monkeypatch.setattr(markdown_render, "get_attachment_metadata", _fake_metadata)
        md = "![alt](attachment://own-1)"
        doc = _load_docx(await markdown_to_docx(md, conversation_id="conv_A"))
        assert _embedded_image_count(doc) == 1


async def test_footnotes_keep_numbered_references_destinations_and_separate_note_paragraphs():
    md = (
        "## Heading[^review]\n\nRead **the review[^review]**.\n\n"
        "| Evidence |\n| --- |\n| Regional[^other] |\n\n> Another note[^other].\n\n"
        "Unresolved [^missing].\n\n```text\nLiteral [^review].\n```\n\n"
        "[^other]: Independent evidence.\n\n"
        "[^review]: Checked by **Alex Reviewer**.\n\n    A second paragraph with a [record](https://example.com/review).\n"
    )
    doc = _load_docx(await markdown_to_docx(md, conversation_id="test-conversation"))
    paragraphs = [p.text for p in doc.paragraphs]
    assert paragraphs[:2] == ["Heading[1]", "Read the review[1:1]."]
    assert doc.tables[0].cell(1, 0).text == "Regional[2]"
    assert any(p.text == "Another note[2:1]." and p.style.name == "Quote" for p in doc.paragraphs)
    assert "Unresolved [^missing]." in paragraphs
    assert "Literal [^review].\n" in paragraphs
    assert any(p.startswith("Checked by Alex Reviewer.") for p in paragraphs)
    assert any(p.startswith("A second paragraph with a record.") for p in paragraphs)
    anchors = {
        element.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}name")
        for element in doc.element.xpath(".//w:bookmarkStart")
    }
    links = doc.element.xpath(".//w:hyperlink[@w:anchor]")
    targets = [link.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}anchor") for link in links]
    assert len(targets) == 8
    assert set(targets) <= anchors
    references = [
        link for link in links if "".join(node.text or "" for node in link.xpath(".//w:t")) in ("[1]", "[1:1]")
    ]
    assert len(references) == 2
    assert references[0].get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}anchor") == references[
        1
    ].get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}anchor")
    assert len(doc.element.xpath(".//w:hyperlink/w:r/w:rPr/w:vertAlign[@w:val='superscript']")) == 4
    assert _hyperlink_targets(doc) == ["https://example.com/review"]


@pytest.mark.parametrize(
    "block",
    [
        '<pre id="destination">Target</pre>',
        '<div id="destination"><p>Target</p></div>',
        '<blockquote id="destination"><p>Target</p></blockquote>',
        '<ul id="destination"><li>Target</li></ul>',
        '<table id="destination"><tr><td>Target</td></tr></table>',
    ],
)
async def test_internal_links_reach_rendered_block_destinations(block):
    doc = _load_docx(await markdown_to_docx(f"[Jump](#destination)\n\n{block}", conversation_id="test-conversation"))
    links = doc.element.xpath(".//w:hyperlink[@w:anchor]")
    assert len(links) == 1
    namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    destination = links[0].get(namespace + "anchor")
    anchors = doc.element.xpath(".//w:bookmarkStart")
    assert [anchor.get(namespace + "name") for anchor in anchors] == [destination]
    target_paragraph = anchors[0].getparent()
    assert "Target" in "".join(target_paragraph.itertext())


async def test_export_without_conversation_never_fetches_tenant_attachment(monkeypatch):
    from unittest.mock import AsyncMock

    fetch = AsyncMock(return_value=_PNG_BYTES)
    monkeypatch.setattr(markdown_render, "fetch_attachment_bytes", fetch)
    doc = _load_docx(await markdown_to_docx("![image](attachment://file-123)", conversation_id=None))
    assert _embedded_image_count(doc) == 0
    assert markdown_render.IMAGE_PLACEHOLDER_TEXT in _all_text(doc)
    fetch.assert_not_awaited()
