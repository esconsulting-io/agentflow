"""Multi-KB retrieval relevance over a small fixture corpus with known answers.

The corpus lives in real PostgreSQL/pgvector rows of three knowledge bases and every query runs through
``search_multiple_kbs``. A deterministic bag-of-words embedder stands in for the paid embedding provider, so
semantic similarity is term overlap; storage, filtering, ranking and fusion are the production path.
"""

from __future__ import annotations

import math
import os
import re
import zlib

import pytest

from framework.knowledge.base import Document
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_models import SearchParams
from framework.knowledge.vectordb.pgvector_db import PGVectorDB
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.vector_store import new_knowledge_base_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.knowledge,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

_DIMENSIONS = 128
_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "do",
        "does",
        "for",
        "from",
        "how",
        "i",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "our",
        "the",
        "to",
        "we",
        "what",
        "when",
        "which",
        "who",
        "with",
    ]
)

_CORPUS: dict[str, dict[str, str]] = {
    "hr": {
        "pto": "Employees accrue paid time off at 1.5 days per month and may carry over five unused vacation days.",
        "parental": "Parental leave provides sixteen weeks of paid leave for birth, adoption or foster placement.",
        "expenses": "Submit travel expense reports with receipts within thirty days of the trip for reimbursement.",
        "remote": "Remote work requires manager approval and a secure home network with company VPN.",
        "benefits": "Health insurance enrollment opens each November; dental and vision plans are optional.",
    },
    "engineering": {
        "deploy": "Production deploys run through the release pipeline after canary checks pass in staging.",
        "oncall": "The on-call engineer acknowledges pages within fifteen minutes and opens an incident channel.",
        "rollback": "Roll back a failed release by redeploying the previous image digest from the pipeline.",
        "database": "Database migrations must be backwards compatible and reviewed before the deploy window.",
        "secrets": "Rotate API secrets quarterly and store them in the vault, never in source control.",
    },
    "sales": {
        "discount": "Discounts above twenty percent need approval from the regional sales director.",
        "pipeline": "Update opportunity stages in the CRM weekly so the sales pipeline forecast stays accurate.",
        "renewal": "Start renewal conversations ninety days before the contract end date.",
        "demo": "Book product demos through the shared calendar and send the agenda one day ahead.",
        "pricing": "Enterprise pricing is quoted per seat with annual billing and volume tiers.",
    },
}

_QUERIES: list[tuple[str, tuple[str, str]]] = [
    ("vacation days carry over", ("hr", "pto")),
    ("weeks of parental leave for adoption", ("hr", "parental")),
    ("travel expense receipts reimbursement", ("hr", "expenses")),
    ("roll back a failed release", ("engineering", "rollback")),
    ("on-call engineer acknowledges pages", ("engineering", "oncall")),
    ("where to store API secrets", ("engineering", "secrets")),
    ("discount approval from the sales director", ("sales", "discount")),
    ("start contract renewal conversations", ("sales", "renewal")),
    ("enterprise per seat pricing", ("sales", "pricing")),
    ("health insurance enrollment dental", ("hr", "benefits")),
]


def _tokens(text: str) -> list[str]:
    return [token for token in re.findall(r"[a-z0-9]+", text.lower()) if token not in _STOPWORDS]


class _BagOfWordsEmbedder:
    """Hashes each token into one of ``_DIMENSIONS`` buckets; ``seed`` gives a distinct, incompatible model.

    ``shared_weight`` adds that much of one axis every text shares, which compresses all of the model's cosines
    towards 1, as a model whose unrelated pairs score high does.
    """

    def __init__(self, seed: int = 0, *, shared_weight: float = 0.0) -> None:
        self.seed = seed
        self.shared_weight = shared_weight
        self.model = f"test/bag-of-words-{seed}" + (f"-shared-{shared_weight}" if shared_weight else "")

    def embed(self, text: str) -> list[float]:
        vector = [0.0] * _DIMENSIONS
        for token in _tokens(text):
            vector[zlib.crc32(f"{self.seed}:{token}".encode()) % (_DIMENSIONS - 1)] += 1.0
        norm = math.sqrt(sum(value * value for value in vector))
        vector = [value / norm for value in vector]
        vector[_DIMENSIONS - 1] = self.shared_weight
        norm = math.sqrt(sum(value * value for value in vector))
        return [value / norm for value in vector]

    async def prepare_model(self, _tenant_id: str | None) -> str:
        return self.model

    async def embed_queries(self, queries: list[str]) -> list[list[float]]:
        return [self.embed(query) for query in queries]

    async def embed_query(self, query: str) -> list[float]:
        return self.embed(query)


async def _knowledge_base(tenant: str, name: str, embedder: _BagOfWordsEmbedder) -> KnowledgeBase:
    database = PGVectorDB(kb_id=await new_knowledge_base_id(tenant, name=name))
    for document_id, content in _CORPUS[name].items():
        await database.add_document_chunks(
            document_id=document_id,
            chunks=[Document(id=f"{name}-{document_id}", content=content, metadata={"chunk_index": 0})],
            embeddings=[embedder.embed(content)],
            file_hash=f"hash-{name}-{document_id}",
            source_file=f"{document_id}.txt",
            s3_key=f"knowledge_bases/{database.kb_id}/{document_id}.txt",
        )
    kb = make_knowledge_base(
        name=name, description=f"{name} fixture", source_paths=[], tenant="tenant-a", embedding_model=embedder.model
    )
    kb._id = database.kb_id
    kb._vector_db = database
    kb._embedder = embedder
    kb._initialized = True
    return kb


async def _ranked_answers(
    knowledge_bases: list[KnowledgeBase], search_type: str, *, limit: int = 5
) -> list[int | None]:
    """The 1-based rank of each query's known answer in the fused results, or ``None`` when it is missing."""
    names = {kb.id: kb.name for kb in knowledge_bases}
    ranks: list[int | None] = []
    for query, expected in _QUERIES:
        result = await search_multiple_kbs(
            knowledge_bases=knowledge_bases,
            params=SearchParams(
                query=query, top_k=limit, search_type=search_type, similarity_threshold=0.0, enable_mmr=False
            ),
            limit=limit,
        )
        found = [(names[item["kb_id"]], item["chunk"]["document_id"]) for item in result["results"]]
        ranks.append(found.index(expected) + 1 if expected in found else None)
    return ranks


def _relevance(ranks: list[int | None]) -> tuple[float, float]:
    """Hit rate at rank 1 and mean reciprocal rank over the query set."""
    hit_at_1 = sum(1 for rank in ranks if rank == 1) / len(ranks)
    mrr = sum(1 / rank for rank in ranks if rank is not None) / len(ranks)
    return hit_at_1, mrr


@pytest.mark.asyncio
@pytest.mark.parametrize("search_type", ["hybrid", "semantic", "keyword"])
async def test_known_answers_rank_first_across_shared_model_kbs(processing_tenant, search_type: str) -> None:
    embedder = _BagOfWordsEmbedder()
    knowledge_bases = [await _knowledge_base(processing_tenant, name, embedder) for name in _CORPUS]

    ranks = await _ranked_answers(knowledge_bases, search_type)
    hit_at_1, mrr = _relevance(ranks)
    print(f"[relevance] shared-model {search_type}: hit@1={hit_at_1:.2f} mrr={mrr:.3f} ranks={ranks}")

    assert all(rank is not None for rank in ranks), ranks
    assert hit_at_1 >= 0.9
    assert mrr >= 0.95


@pytest.mark.asyncio
async def test_each_embedding_model_ranks_its_own_kbs_and_models_merge_by_rank(processing_tenant) -> None:
    """Each KB is searched with its own model's query vector; one model's answers rank within each list's top."""
    knowledge_bases = [
        await _knowledge_base(processing_tenant, "hr", _BagOfWordsEmbedder(seed=0)),
        await _knowledge_base(processing_tenant, "engineering", _BagOfWordsEmbedder(seed=1)),
        await _knowledge_base(processing_tenant, "sales", _BagOfWordsEmbedder(seed=2)),
    ]

    ranks = await _ranked_answers(knowledge_bases, "semantic")
    hit_at_1, mrr = _relevance(ranks)
    print(f"[relevance] mixed-model semantic: hit@1={hit_at_1:.2f} mrr={mrr:.3f} ranks={ranks}")

    # Three models give three lists whose leaders tie on rank, so every answer is among the first three.
    assert all(rank is not None and rank <= 3 for rank in ranks), ranks


@pytest.mark.asyncio
async def test_a_model_with_inflated_cosines_does_not_crowd_out_another_models_answers(processing_tenant) -> None:
    """Fails when raw cosines of different embedding models are ranked against each other.

    The engineering KB's model scores every pair at 0.8 or more, above the HR model's answers, so a shared cosine
    ranking fills the limit with unrelated engineering chunks.
    """
    knowledge_bases = [
        await _knowledge_base(processing_tenant, "hr", _BagOfWordsEmbedder(seed=0)),
        await _knowledge_base(processing_tenant, "engineering", _BagOfWordsEmbedder(seed=1, shared_weight=3.0)),
    ]
    hr_queries = [(query, expected) for query, expected in _QUERIES if expected[0] == "hr"]
    names = {kb.id: kb.name for kb in knowledge_bases}

    for query, expected in hr_queries:
        result = await search_multiple_kbs(
            knowledge_bases=knowledge_bases,
            params=SearchParams(
                query=query, top_k=2, search_type="semantic", similarity_threshold=0.0, enable_mmr=False
            ),
            limit=2,
        )
        found = [(names[item["kb_id"]], item["chunk"]["document_id"]) for item in result["results"]]
        assert expected in found, (query, found)
