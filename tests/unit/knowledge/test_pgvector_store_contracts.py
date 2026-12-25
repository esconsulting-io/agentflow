from __future__ import annotations

from datetime import datetime

import pytest

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.knowledge.chunking import _document_metadata_fields
from agentflow_core.knowledge.metadata_extractor import metadata_extractor
from agentflow_core.knowledge.vectordb.pgvector_db import PGVectorDB


def test_a_store_requires_its_kb_id():
    with pytest.raises(TypeError):
        PGVectorDB(
            embedding_model=DEFAULT_EMBEDDING_MODEL,
        )  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="non-empty kb_id"):
        PGVectorDB(embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id="")


async def test_office_core_property_dates_are_stored_as_utc(tmp_path):
    import docx

    path = tmp_path / "dated.docx"
    document = docx.Document()
    document.add_paragraph("Body")
    document.core_properties.created = datetime(2021, 5, 4, 3, 2, 1)
    document.core_properties.modified = datetime(2022, 6, 7, 8, 9, 10)
    document.save(path)

    fields = _document_metadata_fields(await metadata_extractor.extract_metadata(str(path)))

    assert fields["created_date"] == "2021-05-04T03:02:01+00:00"
    assert fields["modified_date"] == "2022-06-07T08:09:10+00:00"
