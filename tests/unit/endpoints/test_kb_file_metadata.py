import pytest

from app.endpoints.knowledge_bases.file_metadata import first_document_metadata_int, resolve_document_size_bytes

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
