#!/usr/bin/env python3
"""Combined ANN-index + scoring regression suite (supersedes #40/#45).

Runs against a live pgvector database (skipped without DATABASE_URL). Real SQL,
real HNSW indexes, real scoring/recall math — only the embedding *source* is
deterministic so the recall scenario can be constructed exactly. Covers:

* body-only KB → returned similarity == raw cosine (no title/field down-scale)
* a high-title / low-body chunk that the blended score ranks top-k is NOT
  excluded by the body-only ANN prefilter (recall mitigation, option a)
* the inner ANN probe is HNSW-eligible (EXPLAIN: Index Scan using the
  ``vector_cosine_ops`` HNSW index, no full Seq Scan + Sort)
* threshold is applied after optional freshness decay and before RRF in hybrid_search
* keyword path uses websearch_to_tsquery (AND semantics, not forced OR)
"""

import math
import os
import uuid

import pytest

from framework.knowledge.base import Document
from framework.knowledge.vectordb.pgvector_db import PGVectorDB

pytestmark = [pytest.mark.core]

_DIM = 16


def _dsn() -> str | None:
    return os.getenv("DATABASE_URL")


pytest_skip = pytest.mark.skipif(
    not _dsn(),
    reason="DATABASE_URL not configured; set DATABASE_URL to enable PGVector tests",
)


def _unit(seed: int) -> list[float]:
    """Deterministic pseudo-random unit vector for a given seed."""
    vec = [math.sin(seed * 12.9898 + i * 78.233) for i in range(_DIM)]
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(x * x for x in b)) or 1.0
    return dot / (na * nb)


def test_additional_vector_fields_reject_non_sql_identifiers():
    with pytest.raises(ValueError, match="additional_vector_field"):
        PGVectorDB(
            dsn="postgresql://example.invalid/db",
            table_name="kb_documents",
            additional_vector_fields=["summary;DROP TABLE kb_documents"],
        )


async def _fresh_db(additional_vector_fields: list[str] | None = None) -> PGVectorDB:
    dsn = _dsn()
    if not dsn:
        pytest.skip("DATABASE_URL not configured; set DATABASE_URL to enable PGVector tests")
    db = PGVectorDB(
        dsn=dsn.replace("postgresql+asyncpg://", "postgresql://"),
        table_name="kb_documents",
        kb_id=f"anncomb_{uuid.uuid4().hex[:10]}",
        embedding_dim=_DIM,
        additional_vector_fields=additional_vector_fields,
    )
    await db._bootstrap()
    return db


async def _purge(db: PGVectorDB) -> None:
    await db._ensure_pool()
    async with db._pool.acquire() as conn:
        await conn.execute(f"DELETE FROM {db.table_name} WHERE kb_id = $1", db.kb_id)


@pytest.mark.asyncio
@pytest_skip
async def test_body_only_similarity_equals_raw_cosine():
    """ADV-2 P0-3: a body-only KB must not down-scale by (1 - title_alpha)."""
    db = await _fresh_db()
    try:
        q = _unit(1)
        doc_emb = _unit(2)
        await db.add_document_chunks(
            document_id="d1",
            chunks=[Document(id="c1", content="body only chunk", metadata={"document_uuid": "u1", "chunk_index": 0})],
            embeddings=[doc_emb],
            file_hash="h",
            source_file="f.txt",
            s3_key="knowledge_bases/test/source.txt",
        )

        # Non-zero title/field alphas even though NO title/field column exists:
        # renormalization over emitted terms must cancel them out.
        results = await db._semantic_search(q, top_k=1, title_alpha=0.3, field_alphas={"summary": 0.2})
        assert len(results) == 1
        expected = _cosine(q, doc_emb)
        actual = float(results[0][1])
        assert actual == pytest.approx(expected, abs=1e-6), (
            f"body-only similarity {actual} must equal raw cosine {expected} "
            "(weights must renormalize to body-only when no title/field column exists)"
        )
        assert float(results[0][0].metadata["semantic_score"]) == pytest.approx(expected, abs=1e-6)
    finally:
        await _purge(db)


@pytest.mark.asyncio
@pytest_skip
async def test_high_title_low_body_chunk_is_recalled():
    """ADV-2 P0-3 recall: option (a) per-field ANN probe must surface a doc the
    body-only prefilter would drop but the blended score ranks top-k."""
    db = await _fresh_db(additional_vector_fields=["title"])
    try:
        # Exact, entropy-free construction so the recall scenario is
        # deterministic regardless of embedding dimensionality:
        #   query          = q
        #   target  body   = -q  (cosine -1 → unique WORST body match)
        #   target  title  =  q  (cosine  1 → best title match)
        #   distractor body =  q  (cosine  1 → always inside the body probe)
        #   distractor title= -q  (cosine -1 → worst title match)
        # With title_alpha=0.9: target blend = 0.1*(-1)+0.9*(1) = 0.8;
        # every distractor blend = 0.1*(1)+0.9*(-1) = -0.8. The body-only
        # prefilter (LIMIT top_k*overfetch) evicts target (worst body); only
        # the title ANN probe can recall it.
        query = _unit(100)
        neg_query = [-x for x in query]

        chunks = [Document(id="target", content="target chunk", metadata={"document_uuid": "ut", "chunk_index": 0})]
        body_embs = [list(neg_query)]
        title_embs = [list(query)]
        # >> top_k*_SEMANTIC_OVERFETCH (5*8=40) distractors, all with a strictly
        # better body than target, so the body-only prefilter drops target.
        n_distractors = 45
        for i in range(n_distractors):
            chunks.append(
                Document(
                    id=f"distract{i}",
                    content=f"distractor {i}",
                    metadata={"document_uuid": f"ud{i}", "chunk_index": 0},
                )
            )
            body_embs.append(list(query))
            title_embs.append(list(neg_query))

        await db.add_document_chunks(
            document_id="recall_doc",
            chunks=chunks,
            embeddings=body_embs,
            file_hash="h",
            source_file="f.txt",
            s3_key="knowledge_bases/test/source.txt",
            title_embeddings=title_embs,
        )

        # Heavy title weight → title term is significant → its own ANN probe
        # surfaces `target` even though its body is the unique worst match.
        results = await db._semantic_search(
            query,
            top_k=5,
            title_alpha=0.9,
            query_title_embedding=query,
        )
        ranked_results = [(d.id, d.metadata.get("document_uuid"), score) for d, score in results]
        uuids = [uuid for _, uuid, _ in ranked_results]
        assert "ut" in uuids, (
            f"high-title/low-body chunk excluded by body-only prefilter; got {ranked_results}. "
            "The per-significant-field ANN probe must widen recall."
        )
        position = uuids.index("ut") if "ut" in uuids else -1
        assert uuids[0] == "ut", (
            f"target should rank #1 with title_alpha=0.9; found at position {position} in {uuids}; "
            f"ranked={ranked_results}"
        )
    finally:
        await _purge(db)


@pytest.mark.asyncio
@pytest_skip
async def test_inner_ann_probe_is_hnsw_eligible():
    """The body probe ORDER BY is the BARE distance operator, so it is
    HNSW-eligible: with the flat fallbacks disabled the planner must use the
    ``vector_cosine_ops`` HNSW index. (On a tiny table the cost model otherwise
    prefers a Seq Scan + Sort — that is a planner cost choice, not a statement
    about eligibility, which is what this contract guarantees.)"""
    db = await _fresh_db()
    try:
        chunks = []
        embs = []
        for i in range(60):
            chunks.append(
                Document(id=f"e{i}", content=f"chunk {i}", metadata={"document_uuid": f"ue{i}", "chunk_index": 0})
            )
            embs.append(_unit(500 + i))
        await db.add_document_chunks(
            document_id="explain_doc",
            chunks=chunks,
            embeddings=embs,
            file_hash="h",
            source_file="f.txt",
            s3_key="knowledge_bases/test/source.txt",
        )

        await db._ensure_pool()
        async with db._pool.acquire() as conn, conn.transaction():
            await conn.execute("SET LOCAL hnsw.ef_search = 100")
            # Disable the flat-scan alternatives so the planner can only honour
            # the ORDER BY via an index. A bare ``col <=> $vec`` ORDER BY is
            # HNSW-satisfiable; a blended/aliased ORDER BY would NOT be and
            # would force a Sort here.
            await conn.execute("SET LOCAL enable_seqscan = off")
            vec_lit = "[" + ", ".join(str(float(x)) for x in _unit(7)) + "]"
            plan_rows = await conn.fetch(
                f"EXPLAIN (ANALYZE, BUFFERS) "
                f"SELECT id FROM {db.table_name} WHERE kb_id = $1 "
                f"ORDER BY embedding <=> $2::vector LIMIT 40",
                db.kb_id,
                vec_lit,
            )
        plan = "\n".join(r[0] for r in plan_rows)
        assert "idx_kb_documents_emb_hnsw" in plan, f"HNSW index not used (not index-eligible):\n{plan}"
        assert "Index Scan using idx_kb_documents_emb_hnsw" in plan, f"expected HNSW Index Scan, got:\n{plan}"
        print("\n=== EXPLAIN (inner ANN probe, flat fallbacks disabled) ===\n" + plan)
    finally:
        await _purge(db)


@pytest.mark.asyncio
@pytest_skip
async def test_threshold_applied_post_freshness_pre_rrf():
    """A stale-but-relevant chunk decayed below threshold by freshness must be
    dropped from the SEMANTIC side, while a strong keyword-only hit survives a
    high semantic threshold (threshold runs post-freshness, pre-RRF)."""
    from datetime import datetime, timedelta, timezone

    db = await _fresh_db()
    try:
        query = _unit(300)
        recent = (datetime.now(timezone.utc)).isoformat()
        very_old = (datetime.now(timezone.utc) - timedelta(days=3650)).isoformat()

        chunks = [
            # High body similarity but VERY old → freshness decays it below thr.
            Document(
                id="stale",
                content="zzz nomatchkeyword stale",
                metadata={"document_uuid": "us", "chunk_index": 0, "modified_date": very_old},
            ),
            # Keyword-only hit (body far from query) but fresh.
            Document(
                id="kwonly",
                content="uniquekeyword_abc present here",
                metadata={"document_uuid": "uk", "chunk_index": 0, "modified_date": recent},
            ),
        ]
        embs = [list(query), _unit(301)]
        await db.add_document_chunks(
            document_id="thr_doc",
            chunks=chunks,
            embeddings=embs,
            file_hash="h",
            source_file="f.txt",
            s3_key="knowledge_bases/test/source.txt",
        )

        results = await db.hybrid_search(
            query_embedding=query,
            query="uniquekeyword_abc",
            top_k=5,
            threshold=0.5,
            search_type="hybrid",
            freshness_boost=True,
            freshness_half_life_days=30.0,
        )
        uuids = [d.metadata.get("document_uuid") for d, _ in results]
        # Keyword-only hit survives the high semantic threshold (not filtered).
        assert "uk" in uuids, f"keyword-only hit must survive semantic threshold; got {uuids}"
        # Stale high-cosine chunk is decayed below threshold and is NOT carried
        # in via the semantic branch (only path it could appear is keyword, and
        # it shares no keyword with the query).
        assert "us" not in uuids, f"stale chunk decayed below threshold must be dropped pre-RRF; got {uuids}"
    finally:
        await _purge(db)


@pytest.mark.asyncio
@pytest_skip
async def test_keyword_uses_websearch_to_tsquery_and_semantics():
    """websearch_to_tsquery keeps AND semantics: a doc missing one query term
    must not match (plainto→OR rewrite previously matched it)."""
    db = await _fresh_db()
    try:
        chunks = [
            Document(id="both", content="alpha and bravo together", metadata={"document_uuid": "ub", "chunk_index": 0}),
            Document(id="alphaonly", content="alpha by itself", metadata={"document_uuid": "ua", "chunk_index": 0}),
        ]
        embs = [_unit(401), _unit(402)]
        await db.add_document_chunks(
            document_id="kw_doc",
            chunks=chunks,
            embeddings=embs,
            file_hash="h",
            source_file="f.txt",
            s3_key="knowledge_bases/test/source.txt",
        )

        results = await db._keyword_search("alpha bravo", top_k=10)
        uuids = {d.metadata.get("document_uuid") for d, _ in results}
        assert "ub" in uuids, f"doc containing both terms must match; got {uuids}"
        assert "ua" not in uuids, f"AND semantics: doc missing 'bravo' must NOT match websearch_to_tsquery; got {uuids}"
    finally:
        await _purge(db)


async def _insert_null_body_row(
    db: PGVectorDB,
    *,
    chunk_id: str,
    document_uuid: str,
    title_vec: list[float],
) -> None:
    """Insert a chunk whose body ``embedding`` is NULL but ``title_embedding``
    is present. ``add_document_chunks`` always writes a non-NULL body, so the
    NULL-body recall path can only be constructed via a direct row write (the
    column is nullable and a real chunk can legitimately lack a body vector
    while still being recalled via its title probe)."""
    await db._ensure_pool()
    async with db._pool.acquire() as conn:
        await conn.execute(
            f"INSERT INTO {db.table_name} "
            f"(id, kb_id, document_id, chunk_index, source_file, content, chunk_metadata, "
            f"embedding, embedding_dim, title_embedding) "
            f"VALUES ($1, $2, $3, 0, 'f.txt', $4, $5, NULL, $6, $7::vector)",
            chunk_id,
            db.kb_id,
            "null_body_doc",
            f"null body chunk {chunk_id}",
            f'{{"document_uuid": "{document_uuid}", "chunk_index": 0}}',
            _DIM,
            "[" + ", ".join(str(float(x)) for x in title_vec) + "]",
        )


@pytest.mark.asyncio
@pytest_skip
async def test_null_body_embedding_chunk_recalled_and_scored_via_title():
    """Regression: a chunk with a NULL body ``embedding`` but a present
    ``title_embedding`` is recalled by the title ANN probe; its blended score
    must survive (the body term is COALESCE'd to 0, not propagating NULL through
    the whole sum). Without the COALESCE the blended ``similarity`` is NULL →
    coerced to 0.0 / ranked NULLS LAST, silently destroying the title
    contribution this exact recall path exists to surface."""
    db = await _fresh_db(additional_vector_fields=["title"])
    try:
        query = _unit(900)
        neg_query = [-x for x in query]

        # The NULL-body target: best possible title match, no body vector.
        await _insert_null_body_row(db, chunk_id="nb_target", document_uuid="unb", title_vec=list(query))

        # Distractors with a present body (worst body match) AND a worst title
        # match, so a surviving blended score for the target must come from its
        # title term — not from accidentally outscoring strong bodies.
        chunks = []
        body_embs = []
        title_embs = []
        n_distractors = 45
        for i in range(n_distractors):
            chunks.append(
                Document(
                    id=f"nbdistract{i}",
                    content=f"null-body distractor {i}",
                    metadata={"document_uuid": f"unbd{i}", "chunk_index": 0},
                )
            )
            body_embs.append(list(neg_query))
            title_embs.append(list(neg_query))
        await db.add_document_chunks(
            document_id="null_body_distractors",
            chunks=chunks,
            embeddings=body_embs,
            file_hash="h",
            source_file="f.txt",
            s3_key="knowledge_bases/test/source.txt",
            title_embeddings=title_embs,
        )

        # Title-weighted config: target title cosine = 1, distractor title
        # cosine = -1; target body is absent → body term must contribute 0
        # (not NULL) so the title term decides the score.
        results = await db._semantic_search(
            query,
            top_k=5,
            title_alpha=0.9,
            query_title_embedding=query,
        )
        ranked = [(d.metadata.get("document_uuid"), float(score)) for d, score in results]
        uuids = [u for u, _ in ranked]

        assert "unb" in uuids, (
            f"NULL-body chunk recalled via title probe was dropped; got {ranked}. "
            "The body blend term must COALESCE to 0 instead of NULL-poisoning the sum."
        )
        target_score = next(s for u, s in ranked if u == "unb")
        assert target_score > 0.0, (
            f"NULL-body chunk scored {target_score} (expected > 0): the title contribution "
            "was destroyed by a NULL body term not wrapped in COALESCE."
        )
        assert uuids[0] == "unb", (
            f"NULL-body high-title chunk should rank #1 with title_alpha=0.9 (its title "
            f"cosine is 1 vs -1 for every distractor); got {ranked}"
        )
        assert uuids[-1] != "unb", f"NULL-body chunk must not be ranked last (NULLS LAST artifact); got {ranked}"
    finally:
        await _purge(db)


@pytest.mark.asyncio
@pytest_skip
async def test_title_only_alpha_null_body_rows_not_all_zero():
    """With ``title_alpha=1.0`` (title-only weighting) a recalled NULL-body row
    must score by its title cosine alone, not collapse to 0.0. Pre-fix every
    NULL-body row's blended score is NULL → 0.0 regardless of title match."""
    db = await _fresh_db(additional_vector_fields=["title"])
    try:
        query = _unit(910)

        # Two NULL-body rows with DIFFERENT title similarity. If the body term
        # poisoned the sum, both would be exactly 0.0; with the fix they score
        # by title cosine and differ.
        await _insert_null_body_row(db, chunk_id="nb_hi", document_uuid="uhi", title_vec=list(query))
        mid = _unit(911)
        await _insert_null_body_row(db, chunk_id="nb_lo", document_uuid="ulo", title_vec=list(mid))

        results = await db._semantic_search(
            query,
            top_k=5,
            title_alpha=1.0,
            query_title_embedding=query,
        )
        by_uuid = {d.metadata.get("document_uuid"): float(score) for d, score in results}

        assert "uhi" in by_uuid and "ulo" in by_uuid, f"both NULL-body rows must be recalled; got {by_uuid}"
        assert by_uuid["uhi"] > 0.0, f"title-only NULL-body row scored {by_uuid['uhi']} (expected > 0); got {by_uuid}"
        assert not (by_uuid["uhi"] == 0.0 and by_uuid["ulo"] == 0.0), (
            f"title-only NULL-body rows must NOT all be 0.0 (NULL body term poisoning the blend); got {by_uuid}"
        )
        expected_hi = _cosine(query, query)
        assert by_uuid["uhi"] == pytest.approx(expected_hi, abs=1e-6), (
            f"title_alpha=1.0 NULL-body score must equal pure title cosine {expected_hi}; got {by_uuid['uhi']}"
        )
        assert by_uuid["uhi"] > by_uuid["ulo"], (
            f"better title match must outscore the weaker one (proves title term, not a 0.0 floor); got {by_uuid}"
        )
    finally:
        await _purge(db)
