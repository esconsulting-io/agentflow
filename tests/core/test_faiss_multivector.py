import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.core, pytest.mark.slow]

from framework.knowledge.base import Document
from framework.knowledge.knowledge_base import KnowledgeBase


@pytest.mark.asyncio
async def test_faiss_multivector_title_alpha_affects_ranking(tmp_path):
    kb = KnowledgeBase(
        name="faiss_multivector_kb",
        description="FAISS multi-vector test",
        source_paths=[],
        vector_db_type="faiss",
        search_type="semantic",
        enable_multi_vector=True,
        multi_vector_fields=["title"],
    )
    await KnowledgeBase.register(kb, auto_initialize=True)

    # Two docs with similar bodies but different titles
    d1 = Document(
        id="t1",
        content="report summary and analysis",
        metadata={"title": "Alpha Topic"},
    )
    d2 = Document(
        id="t2", content="report summary and analysis", metadata={"title": "Beta Topic"}
    )
    docs: list[Document] = [d1, d2]

    body_embs = await kb.embedder.embed_documents([d.content for d in docs])
    title_embs = await kb.embedder.embed_documents(
        [d.metadata.get("title", "") for d in docs]
    )

    # Insert with explicit title embeddings so FAISS creates/uses a title index
    await kb.vector_db.add_documents(docs, body_embs, title_embeddings=title_embs)

    # Query emphasizes title via title_alpha, with query title embedding similar to d1
    query = "Alpha Topic"
    query_body_emb = await kb.embedder.embed_query(query)
    query_title_emb = await kb.embedder.embed_query(query)

    results = await kb.vector_db.search(
        query_embedding=query_body_emb,
        top_k=2,
        threshold=0.0,
        query=query,
        search_type="semantic",
        title_alpha=0.8,
        query_title_embedding=query_title_emb,
    )
    assert len(results) >= 2
    assert results[0][0].id == "t1"
