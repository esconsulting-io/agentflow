import pytest

from app.endpoints.knowledge_bases.file_metadata import (
    derive_document_file_type,
    derive_document_media_type,
    derive_document_viewer_media_type,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_website_source_type_wins_over_dotted_host_suffix() -> None:
    document = {"source_file": "https://github.com/", "source_type": "website"}
    filename = "github.com"

    assert derive_document_file_type(filename, document) == "HTML"
    assert derive_document_media_type(filename, document) == "text/html"


def test_document_media_type_prefers_explicit_content_type_and_strips_parameters() -> None:
    assert derive_document_media_type("report.md", {"content_type": "text/plain; charset=utf-8"}) == "text/plain"


def test_kb_default_website_source_does_not_mask_normal_document_suffix() -> None:
    document = {"source_file": "notes.md"}

    assert derive_document_file_type("notes.md", document, default_source_type="website") == "MD"
    assert derive_document_media_type("notes.md", document, default_source_type="website") == "text/markdown"


def test_kb_default_website_source_classifies_url_path_as_html() -> None:
    document = {"source_file": "https://github.com/"}

    assert derive_document_file_type("github.com", document, default_source_type="website") == "HTML"
    assert derive_document_media_type("github.com", document, default_source_type="website") == "text/html"


def test_no_s3_website_viewer_uses_extracted_text_media_type() -> None:
    assert (
        derive_document_viewer_media_type("docs", {"source_file": "https://example.com/docs", "source_type": "website"})
        == "text/plain"
    )


def test_s3_website_viewer_keeps_authoritative_html_media_type() -> None:
    assert (
        derive_document_viewer_media_type(
            "docs.html",
            {
                "source_file": "https://example.com/docs",
                "source_type": "website",
                "s3_key": "knowledge_bases/kb/docs.html",
                "content_type": "text/html; charset=utf-8",
            },
        )
        == "text/html"
    )
