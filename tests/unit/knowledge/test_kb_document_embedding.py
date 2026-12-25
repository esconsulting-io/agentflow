"""Document-embedding contract for ``KnowledgeBase.build_or_load``.

All texts (chunk contents + multi-vector field values) are embedded via ONE
``embed_documents`` call, so tenant budget/RPM capacity is reserved once per
logical request instead of once per field. Transient-error retry is per provider
batch inside the embedder (``tests/unit/framework/test_litellm_embedder.py``).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from agentflow_core.knowledge.base import Document
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from tests.fixtures.knowledge_bases import make_knowledge_base


class VocabEmbedder:
    """Fake embedder that counts calls and returns a distinct vector per text."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self._vocab: dict[str, int] = {}
        self.initialize = AsyncMock()

    def vector_for(self, text: str) -> list[float]:
        return [float(self._vocab.setdefault(text, len(self._vocab)))]

    async def embed_documents(self, documents: list[str]) -> list[list[float]]:
        self.calls.append(list(documents))
        return [self.vector_for(text) for text in documents]


def _make_kb_with_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    embedder: VocabEmbedder,
    *,
    multi_vector_fields: list[str] | None = None,
) -> tuple[KnowledgeBase, MagicMock]:
    source_path = tmp_path / "dummy.txt"
    source_path.write_text("hello")
    kb = make_knowledge_base(
        name="kb",
        description="test",
        source_paths=[str(source_path)],
        tenant="tenant-a",
        multi_vector_fields=multi_vector_fields,
    )
    kb._db_backed = True

    class ThreeChunkSource:
        async def load(self):
            yield Document(
                id="doc_0",
                content="chunk zero",
                metadata={"source_file": str(source_path), "document_title": "Title A", "description": "Description A"},
            )
            yield Document(
                id="doc_1",
                content="chunk one",
                metadata={"source_file": str(source_path), "document_title": "", "description": None},
            )
            yield Document(
                id="doc_2",
                content="chunk two",
                metadata={"source_file": str(source_path), "document_title": "Title C", "description": "  "},
            )

    fake_vector_db = MagicMock()
    fake_vector_db.add_document_chunks = AsyncMock()

    monkeypatch.setattr(kb, "_is_cache_valid", AsyncMock(return_value=False))
    monkeypatch.setattr(kb, "_create_source", lambda: ThreeChunkSource())
    monkeypatch.setattr(kb, "_create_vector_db", lambda: fake_vector_db)
    monkeypatch.setattr(kb, "_upload_local_source_object", AsyncMock(return_value="knowledge_bases/kb/source.txt"))
    monkeypatch.setattr(KnowledgeBase, "embedder", property(lambda _self: embedder))
    return kb, fake_vector_db


async def test_build_embeds_contents_and_multi_vector_fields_in_one_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """One logical build => exactly one embed_documents call (one capacity reservation)."""
    embedder = VocabEmbedder()
    kb, _ = _make_kb_with_source(monkeypatch, tmp_path, embedder, multi_vector_fields=["title", "description"])

    await kb.build_or_load()

    assert len(embedder.calls) == 1
    assert embedder.calls[0] == ["chunk zero", "chunk one", "chunk two", "Title A", "Title C", "Description A"]


@pytest.mark.parametrize("returned_vectors", [[], [[0.0]] * 7], ids=["short", "extra"])
async def test_embedding_count_mismatch_fails_before_index_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path, returned_vectors: list[list[float]]
) -> None:
    embedder = VocabEmbedder()
    embedder.embed_documents = AsyncMock(return_value=returned_vectors)
    kb, fake_vector_db = _make_kb_with_source(monkeypatch, tmp_path, embedder, multi_vector_fields=["title"])

    with pytest.raises(RuntimeError, match="Embedding provider returned"):
        await kb.build_or_load()

    fake_vector_db.add_document_chunks.assert_not_awaited()


async def test_multi_vector_result_shape_preserves_none_gaps(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Equivalence guard: per-chunk vectors and optional-field None positions match
    the pre-consolidation contract. This test passes on both the fan-out baseline
    and the single-call implementation."""
    embedder = VocabEmbedder()
    kb, fake_vector_db = _make_kb_with_source(
        monkeypatch, tmp_path, embedder, multi_vector_fields=["title", "description"]
    )

    await kb.build_or_load()

    kwargs = fake_vector_db.add_document_chunks.await_args.kwargs
    assert kwargs["embeddings"] == [
        embedder.vector_for("chunk zero"),
        embedder.vector_for("chunk one"),
        embedder.vector_for("chunk two"),
    ]
    assert kwargs["title_embeddings"] == [embedder.vector_for("Title A"), None, embedder.vector_for("Title C")]
    assert kwargs["additional_field_embeddings"] == {"description": [embedder.vector_for("Description A"), None, None]}
