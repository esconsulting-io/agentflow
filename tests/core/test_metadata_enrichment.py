from framework.knowledge.base.document import Document, DocumentMetadata
from framework.knowledge.search_models import SearchResult


def test_metadata_enrichment_with_pydantic_metadata():
    doc = Document(content="hello", metadata=DocumentMetadata(title="t"))
    sr = SearchResult(document=doc, score=0.9, source_query="q", source_type="semantic")
    enriched = sr.to_document(kb_name="kb", enable_surrounding_chunks=True)

    # Ensure enrichment is attached without dict item assignment errors
    assert enriched.metadata is not None
    # Enrichment goes into custom
    assert isinstance(enriched.metadata.custom, dict)
    assert enriched.metadata.custom.get('knowledge_base') == 'kb'
    assert enriched.metadata.custom.get('neighboring_chunks_applied') is True




