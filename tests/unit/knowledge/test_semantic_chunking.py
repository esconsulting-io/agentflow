"""Semantic chunking: real boundary detection, budgets, fingerprints, wiring.

These tests run the real chonkie chunker with the pinned local model2vec
boundary model (revision-pinned, deterministic, CPU-only), so boundary
assertions are exact rather than mocked.
"""

import io
from pathlib import Path

from fastapi import UploadFile
import pytest

from framework.knowledge import chunking
from framework.knowledge.chunking import (
    ChunkingConfig,
    ChunkingOverrides,
    ChunkingStrategy,
    DocumentSplitter,
    SemanticChunkingUnavailableError,
    _count_tokens,
    get_supported_chunking_strategies,
    parse_chunking_strategy,
)
from framework.knowledge.kb_persistence import build_kb_cache_fingerprint
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.sources.file import FileKnowledgeSource

pytestmark = pytest.mark.unit

_FINANCE_SENTENCES = [
    "The central bank raised interest rates by a quarter point this week.",
    "Bond yields climbed sharply as investors priced in tighter monetary policy.",
    "Equity markets wobbled while traders digested the inflation report.",
    "The quarterly earnings of the major banks beat consensus estimates.",
    "Analysts expect credit conditions to tighten through the rest of the year.",
    "Currency markets saw the dollar strengthen against a basket of peers.",
    "Corporate treasurers are refinancing debt before borrowing costs rise further.",
    "The regulator published new capital requirements for systemically important lenders.",
    "Hedge funds rotated out of growth stocks and into defensive value names.",
    "Consumer spending data suggested the economy remains surprisingly resilient.",
]
_COOKING_SENTENCES = [
    "Begin by dicing the onions finely and sweating them in warm butter.",
    "Add the crushed garlic and stir until the kitchen smells fragrant.",
    "Deglaze the pan with a generous splash of dry white wine.",
    "Simmer the tomatoes slowly until the sauce thickens and turns glossy.",
    "Season the ragu with fresh basil, oregano, and a pinch of sugar.",
    "Cook the pasta in well salted water until it is just al dente.",
    "Reserve a cup of the starchy cooking water before draining the noodles.",
    "Toss the pasta through the sauce with a drizzle of olive oil.",
    "Finish each plate with grated parmesan and torn basil leaves.",
    "Serve immediately with warm crusty bread and a simple green salad.",
]
_FINANCE = " ".join(_FINANCE_SENTENCES)
_COOKING = " ".join(_COOKING_SENTENCES)
_TWO_TOPIC_TEXT = _FINANCE + " " + _COOKING

_FINANCE_MARKERS = ("interest rates", "bond yields", "hedge funds")
_COOKING_MARKERS = ("pasta", "onions", "parmesan")


def _mentions(content: str, markers: tuple[str, ...]) -> bool:
    lowered = content.lower()
    return any(marker in lowered for marker in markers)


def _semantic_chunker(**overrides) -> chunking.SemanticChunker:
    config = ChunkingConfig(
        strategy=ChunkingStrategy.SEMANTIC,
        chunk_size=overrides.pop("chunk_size", 2048),
        **overrides,
    )
    chunker = DocumentSplitter.create_chunker(config)
    assert isinstance(chunker, chunking.SemanticChunker)
    return chunker


def test_semantic_chunking_splits_at_topic_boundary() -> None:
    docs = _semantic_chunker().chunk_text(_TWO_TOPIC_TEXT, metadata={"source_file": "topics.txt"})

    assert len(docs) >= 2
    assert all(doc.metadata["chunk_strategy"] == "semantic" for doc in docs)

    # No chunk straddles the finance -> cooking topic shift.
    assert not any(
        _mentions(doc.content, _FINANCE_MARKERS) and _mentions(doc.content, _COOKING_MARKERS) for doc in docs
    )

    # A chunk starts exactly at the first cooking sentence.
    cooking_start = len(_FINANCE) + 1
    assert cooking_start in [doc.metadata["chunk_position"] for doc in docs]

    # Native chonkie offsets are verbatim source positions, in document order.
    positions = [doc.metadata["chunk_position"] for doc in docs]
    assert positions == sorted(positions)
    for doc in docs:
        start = doc.metadata["chunk_position"]
        assert _TWO_TOPIC_TEXT[start : start + len(doc.content)] == doc.content
        assert doc.metadata["chunk_end_position"] == start + len(doc.content)


def test_semantic_chunking_enforces_chunk_size_budget_in_cl100k_tokens() -> None:
    single_topic = " ".join([_FINANCE] * 3)
    docs = _semantic_chunker(chunk_size=100).chunk_text(single_topic, metadata={"source_file": "budget.txt"})

    assert len(docs) > 1
    assert all(_count_tokens(doc.content) <= 100 for doc in docs)


def test_semantic_chunker_budget_tokenizer_matches_tiktoken() -> None:
    """chonkie must count chunk_size in the same cl100k units as every other chunker."""
    inner = _semantic_chunker()._chonkie_chunker()
    sample = "The quarterly earnings report exceeded analyst expectations by a wide margin."
    assert inner.tokenizer.count_tokens(sample) == _count_tokens(sample)


def test_semantic_chunking_attributes_page_numbers_from_markers() -> None:
    paged = f"--- Page 1 ---\n{_FINANCE}\n--- Page 2 ---\n{_COOKING}"
    chunker = _semantic_chunker()
    import asyncio

    docs = asyncio.run(chunker.chunk_text_with_metadata(paged, metadata={"source_file": "paged.txt"}))

    cooking_pages = {doc.metadata.get("page_number") for doc in docs if _mentions(doc.content, _COOKING_MARKERS)}
    finance_pages = {doc.metadata.get("page_number") for doc in docs if _mentions(doc.content, _FINANCE_MARKERS)}
    assert finance_pages == {1}
    assert cooking_pages == {2}


def test_semantic_chunking_fails_loudly_when_model_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    import huggingface_hub

    def _no_model(*_args, **_kwargs):
        raise OSError("hub unreachable")

    monkeypatch.setattr(chunking, "_semantic_embeddings", None)
    monkeypatch.setattr(huggingface_hub, "snapshot_download", _no_model)

    chunker = _semantic_chunker()
    with pytest.raises(SemanticChunkingUnavailableError, match="potion-base-32M"):
        chunker.chunk_text(_TWO_TOPIC_TEXT, metadata={"source_file": "gap.txt"})


def test_semantic_strategy_is_a_first_class_strategy() -> None:
    assert parse_chunking_strategy("semantic") is ChunkingStrategy.SEMANTIC

    listed = {item["value"]: item for item in get_supported_chunking_strategies()}
    assert listed["semantic"]["available"] is True
    # Cost honesty: the description states the local-model indexing cost.
    assert "local" in listed["semantic"]["description"]
    assert "no API cost" in listed["semantic"]["description"]


def _kb(strategy: str | None, name: str) -> KnowledgeBase:
    return KnowledgeBase(
        name=name,
        description="",
        source_paths=["/tmp/doc.txt"],
        source_type="file",
        chunking_strategy=strategy,
    )


def test_semantic_detector_identity_enters_cache_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    semantic_kb = _kb("semantic", "fp-semantic")
    recursive_kb = _kb("recursive", "fp-recursive")

    semantic_before = build_kb_cache_fingerprint(semantic_kb)
    recursive_before = build_kb_cache_fingerprint(recursive_kb)
    assert semantic_before != recursive_before

    # A boundary-model change must rebuild semantic KBs...
    monkeypatch.setattr(chunking, "SEMANTIC_BOUNDARY_MODEL", "minishlab/potion-base-8M")
    assert build_kb_cache_fingerprint(semantic_kb) != semantic_before
    # ...while leaving non-semantic KBs untouched.
    assert build_kb_cache_fingerprint(recursive_kb) == recursive_before


def test_semantic_detector_knob_change_enters_cache_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    semantic_kb = _kb("semantic", "fp-knobs")
    before = build_kb_cache_fingerprint(semantic_kb)

    monkeypatch.setitem(chunking._SEMANTIC_CHONKIE_PARAMS, "threshold", 0.5)
    assert build_kb_cache_fingerprint(semantic_kb) != before


def test_token_chunking_engine_identity_enters_cache_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    token_kb = _kb("token", "fp-token")
    before = build_kb_cache_fingerprint(token_kb)

    monkeypatch.setattr(chunking.importlib_metadata, "version", lambda name: "future" if name == "chonkie" else "1")
    assert build_kb_cache_fingerprint(token_kb) != before


@pytest.mark.asyncio
async def test_file_ingestion_records_semantic_strategy(tmp_path: Path) -> None:
    doc_path = tmp_path / "topics.txt"
    doc_path.write_text(_TWO_TOPIC_TEXT)

    source = FileKnowledgeSource(
        paths=[str(doc_path)],
        chunking_overrides=ChunkingOverrides(
            chunk_size=None,
            overlap=0.15,
            strategy=ChunkingStrategy.SEMANTIC,
        ),
    )

    docs = [doc async for doc in source.load()]
    assert len(docs) >= 2
    assert {doc.metadata["chunking_strategy"] for doc in docs} == {"semantic"}
    assert {doc.metadata["chunk_strategy"] for doc in docs} == {"semantic"}
    # The overlap-free contract: consecutive chunks never duplicate text.
    reassembled = "".join(doc.content for doc in docs)
    assert reassembled.count(_COOKING_SENTENCES[0]) == 1


@pytest.mark.asyncio
async def test_preview_endpoint_chunks_semantically() -> None:
    from app.endpoints.knowledge_bases import preview
    from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

    upload = UploadFile(file=io.BytesIO(_TWO_TOPIC_TEXT.encode("utf-8")), filename="topics.txt")
    response = await preview.preview_knowledge_base(
        files=[upload],
        chunk_size=None,
        overlap_percentage=0.15,
        chunk_overlap=None,
        chunking_strategy="semantic",
        enable_llm_enrichment=False,
        kb_metadata=None,
        max_files=3,
        max_chunks_per_file=10,
        stream=False,
        flatten=False,
        current_user=authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|semantic"), email="semantic@example.com", tenant_name="syncly"
        ),
    )

    # stream=False takes the JSON branch; assert it so a future signature
    # change surfaces as a clear failure instead of an indexing TypeError.
    assert isinstance(response, dict)

    files = response["preview"]["files"]
    assert files and files[0]["chunks"]
    chunk_strategies = {chunk["metadata"]["chunking_strategy"] for file in files for chunk in file["chunks"]}
    assert chunk_strategies == {"semantic"}
    assert len(files[0]["chunks"]) >= 2
    assert "semantic" in {item["value"] for item in response["preview"]["supported_strategies"]}
