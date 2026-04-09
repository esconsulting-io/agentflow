"""Tests for framework.services.docx_export — markdown to DOCX conversion."""

import io

from docx import Document

from framework.services.docx_export import markdown_to_docx


def _load_docx(docx_bytes: bytes) -> Document:
    """Load a Document from bytes for inspection."""
    return Document(io.BytesIO(docx_bytes))


def _all_text(doc: Document) -> str:
    """Extract all paragraph text from a Document."""
    return "\n".join(p.text for p in doc.paragraphs)


class TestMarkdownToDocx:
    def test_returns_bytes(self):
        result = markdown_to_docx("Hello world")
        assert isinstance(result, bytes)
        assert len(result) > 0

    def test_title_appears_as_heading(self):
        doc = _load_docx(markdown_to_docx("Content here", title="My Report"))
        assert doc.paragraphs[0].text == "My Report"
        assert doc.paragraphs[0].style.name in ("Title", "Heading 0")

    def test_no_title_skips_heading(self):
        doc = _load_docx(markdown_to_docx("Just content"))
        assert doc.paragraphs[0].text == "Just content"

    def test_headings_mapped_to_levels(self):
        md = "# H1\n\n## H2\n\n### H3"
        doc = _load_docx(markdown_to_docx(md))
        headings = [p for p in doc.paragraphs if p.style.name.startswith("Heading")]
        assert len(headings) == 3
        assert headings[0].text == "H1"
        assert headings[1].text == "H2"
        assert headings[2].text == "H3"

    def test_paragraphs(self):
        md = "First paragraph.\n\nSecond paragraph."
        doc = _load_docx(markdown_to_docx(md))
        text = _all_text(doc)
        assert "First paragraph." in text
        assert "Second paragraph." in text

    def test_bold_text(self):
        doc = _load_docx(markdown_to_docx("This is **bold** text."))
        runs = [r for p in doc.paragraphs for r in p.runs]
        bold_runs = [r for r in runs if r.bold]
        assert any("bold" in r.text for r in bold_runs)

    def test_italic_text(self):
        doc = _load_docx(markdown_to_docx("This is *italic* text."))
        runs = [r for p in doc.paragraphs for r in p.runs]
        italic_runs = [r for r in runs if r.italic]
        assert any("italic" in r.text for r in italic_runs)

    def test_inline_code(self):
        doc = _load_docx(markdown_to_docx("Use `pip install` to install."))
        runs = [r for p in doc.paragraphs for r in p.runs]
        code_runs = [r for r in runs if r.font.name == "Courier New"]
        assert any("pip install" in r.text for r in code_runs)

    def test_code_block(self):
        md = "```python\nprint('hello')\n```"
        doc = _load_docx(markdown_to_docx(md))
        runs = [r for p in doc.paragraphs for r in p.runs]
        code_runs = [r for r in runs if r.font.name == "Courier New"]
        assert any("print" in r.text for r in code_runs)

    def test_unordered_list_uses_bullet_style(self):
        md = "- Item one\n- Item two\n- Item three"
        doc = _load_docx(markdown_to_docx(md))
        list_paras = [p for p in doc.paragraphs if "List Bullet" in (p.style.name or "")]
        assert len(list_paras) == 3
        assert list_paras[0].text == "Item one"

    def test_ordered_list_uses_number_style(self):
        md = "1. First\n2. Second\n3. Third"
        doc = _load_docx(markdown_to_docx(md))
        list_paras = [p for p in doc.paragraphs if "List Number" in (p.style.name or "")]
        assert len(list_paras) == 3

    def test_table_created(self):
        md = "| A | B |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |"
        doc = _load_docx(markdown_to_docx(md))
        assert len(doc.tables) == 1
        table = doc.tables[0]
        assert len(table.rows) == 3  # header + 2 data rows
        assert len(table.columns) == 2
        assert table.rows[0].cells[0].text == "A"
        assert table.rows[1].cells[0].text == "1"

    def test_empty_table_skipped(self):
        doc = _load_docx(markdown_to_docx("Just text, no table."))
        assert len(doc.tables) == 0

    def test_blockquote(self):
        md = "> This is a quote"
        doc = _load_docx(markdown_to_docx(md))
        quote_paras = [p for p in doc.paragraphs if p.style.name == "Quote"]
        assert len(quote_paras) == 1
        assert "This is a quote" in quote_paras[0].text

    def test_horizontal_rule(self):
        md = "Before\n\n---\n\nAfter"
        doc = _load_docx(markdown_to_docx(md))
        text = _all_text(doc)
        assert "___" in text  # rendered as underscores

    def test_link_text_preserved(self):
        md = "Visit [example](https://example.com) for details."
        doc = _load_docx(markdown_to_docx(md))
        text = _all_text(doc)
        assert "example" in text

    def test_nested_list(self):
        md = "- Parent\n  - Child"
        doc = _load_docx(markdown_to_docx(md))
        list_paras = [p for p in doc.paragraphs if "List Bullet" in (p.style.name or "")]
        assert len(list_paras) >= 2

    def test_chart_blocks_stripped(self):
        md = 'Before chart.\n\n```chart\n{"type":"bar","series":[{"data":[1,2]}]}\n```\n\nAfter chart.'
        doc = _load_docx(markdown_to_docx(md))
        text = _all_text(doc)
        assert "Before chart." in text
        assert "After chart." in text
        assert "bar" not in text
        assert "series" not in text

    def test_empty_input(self):
        result = markdown_to_docx("")
        assert isinstance(result, bytes)
        doc = _load_docx(result)
        assert len(doc.paragraphs) >= 0  # valid empty doc

    def test_complex_document(self):
        md = """# Report Title

## Executive Summary

Revenue grew **14%** to $2.1M in Q2.

## Key Metrics

| Metric | Q1 | Q2 |
|--------|----|----|
| Revenue | $1.8M | $2.1M |
| Churn | 3.2% | 2.8% |

## Recommendations

1. Expand into APAC
2. Hire 3 more AEs
3. Launch *self-serve* onboarding

> Note: all numbers are preliminary.

---

For questions, contact the team.
"""
        doc = _load_docx(markdown_to_docx(md, title="Q2 Performance"))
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
