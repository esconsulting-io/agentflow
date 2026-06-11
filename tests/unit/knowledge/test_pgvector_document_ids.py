from __future__ import annotations

import pytest

from framework.knowledge.base import Document
from framework.knowledge.vectordb.pgvector_db import _canonical_document_uuid_source, _document_uuid_for_source

pytestmark = pytest.mark.unit


def test_document_uuid_uses_full_source_file_to_avoid_url_basename_collisions() -> None:
    first = _document_uuid_for_source(
        kb_id="kb-1",
        source_file="https://example.test/docs/pricing",
        document_id="doc-1",
        chunks=[Document(content="pricing", metadata={})],
    )
    second = _document_uuid_for_source(
        kb_id="kb-1",
        source_file="https://example.test/archive/pricing",
        document_id="doc-2",
        chunks=[Document(content="pricing archive", metadata={})],
    )

    assert first != second


def test_document_uuid_uses_document_id_for_file_sources() -> None:
    assert _canonical_document_uuid_source("/tmp/uploads/customer/pricing.pdf", "doc-1") == "doc-1"


def test_document_uuid_distinguishes_same_basename_file_sources_by_document_id() -> None:
    first = _document_uuid_for_source(
        kb_id="kb-1",
        source_file="/tmp/a/pricing.pdf",
        document_id="doc-a",
        chunks=[Document(content="pricing", metadata={})],
    )
    second = _document_uuid_for_source(
        kb_id="kb-1",
        source_file="/tmp/b/pricing.pdf",
        document_id="doc-b",
        chunks=[Document(content="pricing archive", metadata={})],
    )

    assert first != second


def test_document_uuid_honors_upstream_chunk_metadata() -> None:
    assert (
        _document_uuid_for_source(
            kb_id="kb-1",
            source_file="https://example.test/docs/pricing",
            document_id="doc-1",
            chunks=[Document(content="pricing", metadata={"document_uuid": "upstream-document-uuid"})],
        )
        == "upstream-document-uuid"
    )


@pytest.mark.parametrize("document_uuid", [" upstream-document-uuid ", "", None])
def test_document_uuid_rejects_dirty_upstream_chunk_metadata(document_uuid: str | None) -> None:
    with pytest.raises(ValueError, match="document_uuid metadata must be a non-empty, trimmed string"):
        _document_uuid_for_source(
            kb_id="kb-1",
            source_file="https://example.test/docs/pricing",
            document_id="doc-1",
            chunks=[Document(content="pricing", metadata={"document_uuid": document_uuid})],
        )
