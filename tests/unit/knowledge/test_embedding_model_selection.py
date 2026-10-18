from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.knowledge.constants import DEFAULT_EMBEDDING_DIMENSION
from framework.knowledge.exceptions import SearchError
from framework.knowledge.kb_persistence import build_kb_cache_fingerprint, build_kb_config_dict
from framework.knowledge.knowledge_base import KnowledgeBase

pytestmark = pytest.mark.unit


def _kb_with_effective_embedding_model(model: str) -> KnowledgeBase:
    kb = KnowledgeBase(
        name="embedding-model-selection",
        description="",
        source_paths=[],
        tenant="tenant-a",
    )
    kb._embedder = SimpleNamespace(
        model="openai/text-embedding-3-small",
        effective_model=model,
        dimensions=1536,
    )
    return kb


def test_kb_cache_fingerprint_changes_with_effective_embedding_model() -> None:
    small = _kb_with_effective_embedding_model("openai/text-embedding-3-small")
    large = _kb_with_effective_embedding_model("bedrock/amazon.titan-embed-text-v2:0")

    assert build_kb_cache_fingerprint(small) != build_kb_cache_fingerprint(large)


def test_kb_cache_fingerprint_uses_its_prepared_model_snapshot() -> None:
    expected = _kb_with_effective_embedding_model("openai/text-embedding-3-small")
    concurrent = _kb_with_effective_embedding_model("openai/text-embedding-3-large")
    concurrent._prepared_embedding_model = "openai/text-embedding-3-small"

    assert build_kb_cache_fingerprint(concurrent) == build_kb_cache_fingerprint(expected)


@pytest.mark.parametrize("source_type", ["file", "website", "url"])
def test_chunk_configuration_fingerprint_separates_file_membership_from_crawl_sources(source_type: str) -> None:
    kb = _kb_with_effective_embedding_model("openai/text-embedding-3-small")
    kb.source_type = source_type
    kb.source_paths = ["original.md"] if source_type == "file" else ["https://docs.example.com/original"]
    original = build_kb_cache_fingerprint(kb)
    kb.source_paths = ["replacement.md"] if source_type == "file" else ["https://docs.example.com/replacement"]

    if source_type == "file":
        assert build_kb_cache_fingerprint(kb) == original
    else:
        assert build_kb_cache_fingerprint(kb) != original


def test_explicit_embedding_model_is_persisted_and_pinned() -> None:
    kb = KnowledgeBase(
        name="embedding-model-selection",
        description="",
        source_paths=[],
        tenant="tenant-a",
        embedding_model="openai/text-embedding-3-large",
    )

    assert kb.embedding_model == "openai/text-embedding-3-large"
    assert build_kb_config_dict(kb)["embedding_model"] == "openai/text-embedding-3-large"
    assert kb.to_dict()["embedding_model"] == "openai/text-embedding-3-large"
    assert kb.embedder.model == "openai/text-embedding-3-large"
    assert kb.embedder.dimensions == DEFAULT_EMBEDDING_DIMENSION
    assert kb.embedder.resolve_tenant_model_policy is False


@pytest.mark.asyncio
async def test_search_fails_closed_after_the_selected_embedding_model_changes() -> None:
    selected_model = ["openai/text-embedding-3-small"]
    kb = KnowledgeBase(
        name="embedding-model-selection",
        description="",
        source_paths=[],
        tenant="tenant-a",
    )

    async def prepare_model(_tenant_id: str | None) -> str:
        kb._embedder.effective_model = selected_model[0]
        return selected_model[0]

    kb._embedder = SimpleNamespace(
        model="openai/text-embedding-3-small",
        effective_model=selected_model[0],
        prepare_model=prepare_model,
    )
    kb._initialized = True
    await kb._prepare_embedding_model()
    kb._indexed_embedding_model = kb._prepared_embedding_model
    selected_model[0] = "openai/text-embedding-3-large"

    with pytest.raises(SearchError, match="index is out of date or incomplete"):
        await kb.search("what changed?")

    with pytest.raises(SearchError, match="index is out of date or incomplete"):
        await kb.search("what changed again?")

    kb._search_impl = AsyncMock(return_value=[])
    selected_model[0] = "openai/text-embedding-3-small"

    assert await kb.search("what changed back?") == []
    assert kb._embedding_model_mismatch is None


@pytest.mark.asyncio
async def test_runtime_only_search_fails_closed_when_default_model_cache_is_stale() -> None:
    kb = KnowledgeBase(
        name="embedding-model-selection",
        description="",
        source_paths=[],
        tenant="tenant-a",
    )
    kb._db_backed = True
    kb.vector_db_type = "pgvector"
    kb._embedder = SimpleNamespace(
        model="openai/text-embedding-3-small",
        effective_model="openai/text-embedding-3-small",
        initialize=AsyncMock(),
        prepare_model=AsyncMock(return_value="openai/text-embedding-3-small"),
    )
    vector_db = SimpleNamespace(document_count=AsyncMock(return_value=1))
    kb._create_vector_db = lambda: vector_db  # type: ignore[method-assign]
    kb._is_cache_valid = AsyncMock(return_value=False)

    await kb.initialize(load_source=False)

    assert kb._embedding_model_mismatch == "openai/text-embedding-3-small"
