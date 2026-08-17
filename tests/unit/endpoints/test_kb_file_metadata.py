import pytest

from app.endpoints.knowledge_bases.file_metadata import (
    derive_document_file_type,
    derive_document_media_type,
    derive_document_viewer_media_type,
    first_document_metadata_int,
    get_document_filename,
    resolve_document_size_bytes,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_resolve_document_size_bytes_uses_positive_fallback_after_zero_metadata() -> None:
    assert (
        resolve_document_size_bytes(
            {
                "metadata_file_size": 0,
                "file_size": "0",
                "indexed_size_bytes": 1234,
                "content_size_bytes": 5678,
                "content_length": 9012,
            }
        )
        == 1234
    )


def test_resolve_document_size_bytes_returns_zero_when_only_zero_values_exist() -> None:
    assert resolve_document_size_bytes({"metadata_file_size": 0, "content_length": "0"}) == 0


def test_resolve_document_size_bytes_prefers_s3_metadata_even_when_zero() -> None:
    assert resolve_document_size_bytes({"indexed_size_bytes": 1234}, s3_size_bytes=0) == 0


def test_first_document_metadata_int_makes_zero_policy_explicit() -> None:
    doc = {"primary": "0", "fallback": "42"}

    assert first_document_metadata_int(doc, "primary", "fallback") == 0
    assert first_document_metadata_int(doc, "primary", "fallback", allow_zero=False) == 42


def test_website_source_type_wins_over_dotted_host_suffix() -> None:
    document = {"source_file": "https://github.com/", "source_type": "website"}
    filename = get_document_filename(document)

    assert filename == "github.com"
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
