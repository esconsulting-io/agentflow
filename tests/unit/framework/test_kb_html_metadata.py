"""Regression tests for HTML metadata extraction in framework.knowledge.metadata_extractor.

Covers the behavior previously implemented with hand-rolled regex parsing of
``<title>``, ``<hN>``, and ``<meta>`` tags. These tests pin the BeautifulSoup-based
implementation against shapes the regex variant could not handle (entities,
multi-line/attribute-laden tags, etc.).
"""

from __future__ import annotations

import asyncio

from bs4 import BeautifulSoup

from agentflow_core.knowledge.metadata_extractor import MetadataExtractor


def _extract(extractor: MetadataExtractor, content: str) -> dict:
    return asyncio.run(extractor._extract_html_metadata("ignored.html", content))


def _structure(extractor: MetadataExtractor, html: str) -> dict:
    return extractor._extract_html_structure(BeautifulSoup(html, "html.parser"))


def test_extract_html_structure_pulls_title_and_headers():
    extractor = MetadataExtractor()
    html = """
    <html>
      <head><title>  Doc Title  </title></head>
      <body>
        <h1>Top</h1>
        <h2 class="x">Sub</h2>
        <h6 id="z">Deep</h6>
      </body>
    </html>
    """

    structure = _structure(extractor, html)

    assert structure["title"] == "Doc Title"
    assert structure["headers"] == ["# Top", "## Sub", "###### Deep"]
    assert structure["sections"] == []


def test_extract_html_structure_decodes_entities_in_title():
    """BeautifulSoup decodes HTML entities in the title text."""
    extractor = MetadataExtractor()
    html = "<html><head><title>Tom &amp; Jerry</title></head><body></body></html>"

    structure = _structure(extractor, html)

    assert structure["title"] == "Tom & Jerry"


def test_extract_html_structure_handles_nested_markup_in_headers():
    """Header extraction flattens nested inline markup and multi-line content."""
    extractor = MetadataExtractor()
    html = """
    <h1><span>Hello</span> <em>world</em></h1>
    <h2>
      Multi
      line
    </h2>
    """

    structure = _structure(extractor, html)

    assert structure["headers"][0] == "# Hello world"
    # whitespace inside the tag is collapsed/stripped at the boundaries
    assert structure["headers"][1].startswith("## Multi")
    assert structure["headers"][1].endswith("line")


def test_extract_html_structure_skips_blank_headers():
    extractor = MetadataExtractor()
    html = "<h1>  </h1><h2>Real</h2>"

    structure = _structure(extractor, html)

    assert structure["headers"] == ["## Real"]


def test_extract_html_metadata_pulls_known_meta_names():
    extractor = MetadataExtractor()
    html = """
    <html>
      <head>
        <title>T</title>
        <meta name="description" content="A short summary.">
        <meta name="keywords" content="alpha, beta">
        <meta name="author" content="Jane">
        <meta name="ignored-name" content="should not appear">
      </head>
    </html>
    """

    metadata = _extract(extractor, html)

    assert metadata["description"] == "A short summary."
    assert metadata["keywords"] == "alpha, beta"
    assert metadata["author"] == "Jane"
    assert metadata["extraction_method"] == "html_parser"
    assert "ignored-name" not in metadata


def test_extract_html_metadata_ignores_attribute_order_and_quoting():
    """The regex required name= before content= and matched case-insensitively but
    fragilely — BeautifulSoup is order- and quote-agnostic."""
    extractor = MetadataExtractor()
    html = """
    <meta content='attr-order swap' name='description'>
    <meta CONTENT="single quoted, mixed case" NAME="author">
    """

    metadata = _extract(extractor, html)

    assert metadata["description"] == "attr-order swap"
    assert metadata["author"] == "single quoted, mixed case"


def test_extract_html_metadata_decodes_entities_in_content():
    extractor = MetadataExtractor()
    html = '<meta name="description" content="A &amp; B">'

    metadata = _extract(extractor, html)

    assert metadata["description"] == "A & B"


def test_extract_html_metadata_skips_meta_without_content():
    extractor = MetadataExtractor()
    html = '<meta name="description">'

    metadata = _extract(extractor, html)

    assert "description" not in metadata


def test_extract_html_metadata_includes_structure_fields():
    extractor = MetadataExtractor()
    html = "<html><head><title>T</title></head><body><h1>H</h1></body></html>"

    metadata = _extract(extractor, html)

    assert metadata["title"] == "T"
    assert metadata["headers"] == ["# H"]
    assert metadata["sections"] == []
