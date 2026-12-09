"""Multi-KB retrieval relevance over a small fixture corpus with known answers.

The corpus lives in real PostgreSQL/pgvector rows of three knowledge bases and every query runs through
``search_multiple_kbs``. A deterministic bag-of-words embedder stands in for the paid embedding provider, so
semantic similarity is term overlap; storage, filtering, ranking and fusion are the production path.
"""

from __future__ import annotations

import json
import math
import re
from unittest.mock import AsyncMock
import zlib

import pytest

from config.settings import DEFAULT_EMBEDDING_MODEL, settings
from framework.knowledge.base import Document
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_models import SearchParams
from framework.knowledge.vectordb.pgvector_db import PGVectorDB
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.retrieval_metrics import relevance_metrics
from tests.fixtures.vector_store import new_knowledge_base_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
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
    database = PGVectorDB(embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id=await new_knowledge_base_id(tenant, name=name))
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
    knowledge_bases: list[KnowledgeBase],
    search_type: str,
    *,
    limit: int = 10,
    questions: list[tuple[str, tuple[str, str]]] = _QUERIES,
    per_kb_limit: int | None = None,
) -> list[int | None]:
    """The 1-based rank of each query's known answer in the fused results, or ``None`` when it is missing."""
    names = {kb.id: kb.name for kb in knowledge_bases}
    ranks: list[int | None] = []
    for query, expected in questions:
        result = await search_multiple_kbs(
            knowledge_bases=knowledge_bases,
            params=SearchParams(
                query=query, top_k=limit, search_type=search_type, similarity_threshold=0.0, enable_mmr=False
            ),
            limit=limit,
            per_kb_limit=per_kb_limit,
        )
        found = [(names[item["kb_id"]], item["chunk"]["document_id"]) for item in result["results"]]
        ranks.append(found.index(expected) + 1 if expected in found else None)
    return ranks


@pytest.mark.asyncio
@pytest.mark.parametrize("search_type", ["hybrid", "semantic", "keyword"])
async def test_known_answers_rank_first_across_shared_model_kbs(processing_tenant, search_type: str) -> None:
    embedder = _BagOfWordsEmbedder()
    knowledge_bases = [await _knowledge_base(processing_tenant, name, embedder) for name in _CORPUS]

    ranks = await _ranked_answers(knowledge_bases, search_type)
    metrics = relevance_metrics(ranks)
    print(
        "[retrieval_eval]",
        json.dumps({"case": "shared-model", "mode": search_type, "metrics": metrics, "ranks": ranks}),
    )

    assert all(rank is not None for rank in ranks), ranks
    assert metrics["hit@1"] >= 0.9
    assert metrics["mrr"] >= 0.95


@pytest.mark.asyncio
async def test_each_embedding_model_ranks_its_own_kbs_and_models_merge_by_rank(processing_tenant) -> None:
    """Each KB is searched with its own model's query vector; one model's answers rank within each list's top."""
    knowledge_bases = [
        await _knowledge_base(processing_tenant, "hr", _BagOfWordsEmbedder(seed=0)),
        await _knowledge_base(processing_tenant, "engineering", _BagOfWordsEmbedder(seed=1)),
        await _knowledge_base(processing_tenant, "sales", _BagOfWordsEmbedder(seed=2)),
    ]

    ranks = await _ranked_answers(knowledge_bases, "semantic")
    metrics = relevance_metrics(ranks)
    print("[retrieval_eval]", json.dumps({"case": "mixed-model", "metrics": metrics, "ranks": ranks}))

    # Three models give three lists whose leaders tie on rank, so every answer is among the first three.
    assert all(rank is not None and rank <= 3 for rank in ranks), ranks


@pytest.mark.asyncio
async def test_invalid_query_width_isolated_to_its_model_preserves_other_kb_results(processing_tenant, monkeypatch):
    """A provider's oversized vector must not abort the other model's real SQL search."""
    good = await _knowledge_base(processing_tenant, "hr", _BagOfWordsEmbedder(seed=0))
    bad = await _knowledge_base(processing_tenant, "engineering", _BagOfWordsEmbedder(seed=1))
    monkeypatch.setattr(bad.embedder, "embed_queries", AsyncMock(return_value=[[1.0] * 1537]))
    query, expected = next(item for item in _QUERIES if item[1][0] == "hr")
    result = await search_multiple_kbs(
        knowledge_bases=[good, bad],
        params=SearchParams(query=query, top_k=5, search_type="semantic", similarity_threshold=0, enable_mmr=False),
        limit=5,
    )
    assert (result["results"][0]["kb_name"], result["results"][0]["chunk"]["document_id"]) == expected
    assert result["search_metadata"]["knowledge_bases_searched"] == ["hr"]
    errors = result["search_metadata"]["errors"]
    assert [(error["kb_id"], error["kb_name"], error["error"]) for error in errors] == [
        (bad.id, "engineering", "SearchError")
    ]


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


_CONTEXT_POLICIES = [
    ("cedar", 20),
    ("maple", 22),
    ("oak", 23),
    ("pine", 24),
    ("spruce", 25),
    ("birch", 26),
    ("elm", 28),
    ("ash", 29),
    ("fir", 31),
    ("larch", 32),
    ("cypress", 33),
    ("beech", 34),
    ("hickory", 35),
    ("poplar", 37),
]


async def _contextual_knowledge_base(tenant: str) -> KnowledgeBase:
    embedder = _BagOfWordsEmbedder()
    database = PGVectorDB(
        embedding_model=DEFAULT_EMBEDDING_MODEL,
        kb_id=await new_knowledge_base_id(tenant, name="contextual"),
        additional_vector_fields=["context"],
    )
    for anchor, days in _CONTEXT_POLICIES:
        document_id = f"policy-{anchor}"
        content = f"The annual allocation is {days} days."
        context = f"Policy for {anchor} staff annual allowance."
        await database.add_document_chunks(
            document_id=document_id,
            chunks=[Document(content=content, metadata={"chunk_index": 0, "context": context})],
            embeddings=[embedder.embed(content)],
            additional_field_embeddings={"context": [embedder.embed(context)]},
            file_hash=f"context-{anchor}",
            source_file=f"{anchor}.txt",
            s3_key=f"knowledge_bases/{database.kb_id}/{anchor}.txt",
        )
    kb = make_knowledge_base(
        name="contextual", tenant=tenant, embedding_model=embedder.model, contextual_model="test/context-generator"
    )
    kb._id = database.kb_id
    kb._vector_db = database
    kb._embedder = embedder
    kb._initialized = True
    return kb


@pytest.mark.parametrize("search_type", ["semantic", "hybrid"])
async def test_contextual_defaults_recover_ambiguous_policies_without_losing_body_answers(
    processing_tenant, monkeypatch, search_type
):
    """Real ranking with hand-labelled contexts; this does not benchmark a context-generating LLM's quality.

    The header identifying each staff policy lives in the context, while its numeric allowance lives in the body.
    The compact legal candidate budget also proves the context is probed, not merely applied to body survivors.
    """
    kb = await _contextual_knowledge_base(processing_tenant)
    context_questions = [
        (f"{anchor} annual allowance", ("contextual", f"policy-{anchor}")) for anchor, _ in _CONTEXT_POLICIES
    ]
    body_questions = [(f"{days} days", ("contextual", f"policy-{anchor}")) for anchor, days in _CONTEXT_POLICIES]
    profiles = {
        "body_only": {},
        "context_below_probe": {"context": 0.1},
        "context_active": {"context": 0.2},
        "new_default": dict(kb.default_field_alphas),
    }
    report = {}
    for budget in ("default", "compact"):
        with monkeypatch.context() as patch:
            if budget == "compact":
                patch.setattr(settings, "PGVECTOR_SEMANTIC_OVERFETCH", 1)
                patch.setattr(settings, "PGVECTOR_SEMANTIC_CANDIDATE_FLOOR", 1)
            results = {}
            for profile, weights in profiles.items():
                kb.default_field_alphas = weights
                context_ranks = await _ranked_answers(
                    [kb], search_type, questions=context_questions, per_kb_limit=10 if budget == "compact" else None
                )
                body_ranks = await _ranked_answers(
                    [kb], search_type, questions=body_questions, per_kb_limit=10 if budget == "compact" else None
                )
                results[profile] = {"context": relevance_metrics(context_ranks), "body": relevance_metrics(body_ranks)}
            report[budget] = results
    print("[retrieval_eval]", json.dumps({"case": "contextual", "mode": search_type, "metrics": report}))
    for budget in report.values():
        assert budget["context_active"]["context"]["recall@5"] == 1.0
        assert budget["new_default"]["context"]["ndcg@10"] == 1.0
        assert budget["body_only"]["context"]["recall@5"] < 1.0
        assert all(profile["body"]["hit@1"] == 1.0 for profile in budget.values())
    assert report["compact"]["context_below_probe"]["context"]["recall@10"] < 1.0
