"""Search correctness of the pgvector chunk store on a migrated tenant database.

Every test runs against real PostgreSQL with pgvector, the migrated
``kb_documents`` table and its HNSW index. Embeddings are deterministic so each
scenario is exact.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
import uuid

import asyncpg
import pytest
import pytest_asyncio

from config.settings import DEFAULT_EMBEDDING_MODEL
from framework.knowledge.base import Document
from framework.knowledge.chunking import _document_metadata_fields
from framework.knowledge.metadata_extractor import metadata_extractor
from framework.knowledge.multi_kb_search import search_knowledge_bases
from framework.knowledge.search_models import SearchParams
from framework.knowledge.vectordb.pgvector_db import PGVectorDB, fetch_chunk_embeddings
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.vector_store import ranked_chunks, searchable_knowledge_base, tenant_asyncpg_dsn

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]

_DIM = 1536
_HNSW_INDEX = "idx_kb_documents_emb_hnsw"
# One large KB and one KB holding 5% of the shared table, the R1 shape of
# review 19d.
_TABLE_ROWS = 2_000
_SMALL_KB_ROWS = 100


def _unit(seed: int) -> list[float]:
    vec = [math.sin(seed * 12.9898 + i * 78.233) for i in range(_DIM)]
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec]


def _literal(vec: list[float]) -> str:
    return "[" + ",".join(str(x) for x in vec) + "]"


async def _new_kb(tenant: str) -> str:
    kb = make_knowledge_base(name=f"search-correctness-{uuid.uuid4()}", description="Search fixture", tenant=tenant)
    await kb.save_to_database()
    return kb.id


async def _insert_chunks(conn: asyncpg.Connection, kb_id: str, rows: list[tuple[str, str, dict, list[float]]]) -> None:
    await conn.executemany(
        """
        INSERT INTO kb_documents (id, kb_id, document_id, chunk_index, content, chunk_metadata, embedding,
                                  source_file, s3_key, created_at, updated_at, embedding_model)
        VALUES ($1, $2::uuid, $1, 0, $3, $4::jsonb, $5::vector, $1, 'knowledge_bases/' || $2 || '/' || $1, now(), now(),
                'openai/text-embedding-3-small')
        """,
        [(chunk_id, kb_id, content, json.dumps(metadata), _literal(vec)) for chunk_id, content, metadata, vec in rows],
    )


async def _search(
    kb_id: str, query_embedding: list[float], *, top_k: int, query: str = "", search_type: str = "semantic", **params
) -> list[Document]:
    """The documents a search of one KB returns, its queries embedding as ``query_embedding``."""
    kb = searchable_knowledge_base(kb_id, query_embedding=query_embedding)
    search_params = SearchParams(query=query, top_k=top_k, search_type=search_type, enable_mmr=False, **params)
    return (await search_knowledge_bases([kb], search_params, limit=top_k)).documents


@pytest_asyncio.fixture
async def chunk_store(processing_tenant):
    """A raw connection to the tenant database plus a factory for KB-scoped stores."""
    conn = await asyncpg.connect(tenant_asyncpg_dsn())
    try:
        yield conn, lambda kb_id, **kwargs: PGVectorDB(embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id=kb_id, **kwargs)
    finally:
        await conn.close()


async def test_small_kb_in_a_large_shared_table_gets_its_full_semantic_candidate_pool(processing_tenant, chunk_store):
    conn, store = chunk_store
    small_kb, large_kb = await _new_kb(processing_tenant), await _new_kb(processing_tenant)

    # Load first and build the migrated HNSW index afterwards from its own
    # definition: a bulk build is much faster than per-row index inserts.
    index_definition = await conn.fetchval("SELECT indexdef FROM pg_indexes WHERE indexname = $1", _HNSW_INDEX)
    assert index_definition is not None
    await conn.execute(f"DROP INDEX {_HNSW_INDEX}")
    for kb_id, first, count in (
        (small_kb, 0, _SMALL_KB_ROWS),
        (large_kb, _SMALL_KB_ROWS, _TABLE_ROWS - _SMALL_KB_ROWS),
    ):
        await conn.execute(
            """
            INSERT INTO kb_documents (id, kb_id, document_id, chunk_index, content, chunk_metadata, embedding,
                                      source_file, s3_key, created_at, updated_at, embedding_model)
            SELECT 'r' || g, $1::uuid, 'doc-' || g, 0, 'chunk ' || g, '{}'::jsonb,
                   ARRAY(SELECT sin(g * 12.9898 + i * 78.233) FROM generate_series(1, 1536) AS i)::vector,
                   'doc-' || g, 'knowledge_bases/' || $1 || '/doc-' || g, now(), now(), 'openai/text-embedding-3-small'
            FROM generate_series($2::int, $3::int) AS g
            """,
            kb_id,
            first,
            first + count - 1,
        )
    await conn.execute(index_definition)
    await conn.execute("ANALYZE kb_documents")
    # At production table sizes the planner serves a mid-sized KB's probe from
    # the shared HNSW index (R1: 3,000 of 64,200 rows). At this test size it
    # would sort the KB's btree rows instead, so sorting is priced out for every
    # new connection to this database, which leaves the HNSW plan.
    database = await conn.fetchval("SELECT current_database()")
    await conn.execute(f'ALTER DATABASE "{database}" SET enable_sort = off')

    top_k = 50
    db = store(small_kb)
    query = _literal(_unit(-1))
    pool_size = top_k * 4
    probe = (
        "SELECT id FROM kb_documents WHERE kb_id = $1::uuid AND embedding IS NOT NULL "
        "ORDER BY embedding <=> $2::vector LIMIT $3"
    )

    # Precondition, as R1: the planner serves this KB's probe from the shared
    # HNSW index, and a plain filtered scan returns far fewer rows than asked.
    async with conn.transaction():
        await conn.execute(
            f"SET LOCAL enable_sort = off; SET LOCAL hnsw.ef_search = {pool_size}; SET LOCAL hnsw.iterative_scan = off"
        )
        plan = "\n".join(row[0] for row in await conn.fetch("EXPLAIN " + probe, small_kb, query, pool_size))
        starved = await conn.fetch(probe, small_kb, query, pool_size)
    assert _HNSW_INDEX in plan
    assert len(starved) < top_k

    results = await ranked_chunks(db, search_type="semantic", query_embedding=_unit(-1), top_k=top_k)

    assert len(results) == top_k
    small_ids = {row["id"] for row in await conn.fetch("SELECT id FROM kb_documents WHERE kb_id = $1::uuid", small_kb)}
    assert {doc.id for doc, _ in results} <= small_ids


async def test_freshness_decay_reads_aware_naive_and_date_only_dates_as_utc(processing_tenant, chunk_store):
    conn, store = chunk_store
    kb_id = await _new_kb(processing_tenant)
    query = _unit(7)
    now = datetime.now(timezone.utc)
    await _insert_chunks(
        conn,
        kb_id,
        [
            ("aware", "aware", {"modified_date": "2020-01-01T00:00:00+00:00"}, query),
            ("naive", "naive", {"modified_date": "2020-01-01T00:00:00"}, query),
            ("date-only", "date only", {"modified_date": "2020-01-01"}, query),
            ("created-only", "created only", {"created_date": "2020-01-01T00:00:00"}, query),
            ("fresh", "fresh", {"modified_date": now.isoformat()}, query),
            ("undated", "undated", {}, query),
        ],
    )

    results = await _search(
        kb_id, query, top_k=10, similarity_threshold=0.0, freshness_boost=True, freshness_half_life_days=30.0
    )
    scores = {doc.id: doc.metadata["score"] for doc in results}

    expected_old = math.exp(-math.log(2) / 30.0 * (now - datetime(2020, 1, 1, tzinfo=timezone.utc)).days)
    for chunk_id in ("aware", "naive", "date-only", "created-only"):
        assert scores[chunk_id] == pytest.approx(expected_old, rel=0.05)
        assert scores[chunk_id] < 1e-6
    assert scores["fresh"] == pytest.approx(1.0, abs=1e-3)
    assert scores["undated"] == pytest.approx(1.0, abs=1e-6)


async def test_freshness_decay_refuses_a_malformed_stored_date(processing_tenant, chunk_store):
    conn, store = chunk_store
    kb_id = await _new_kb(processing_tenant)
    query = _unit(8)
    await _insert_chunks(conn, kb_id, [("bad", "bad date", {"modified_date": "March 2024"}, query)])

    with pytest.raises(ValueError, match="'bad' has a malformed date"):
        await _search(
            kb_id, query, top_k=5, similarity_threshold=0.0, freshness_boost=True, freshness_half_life_days=30.0
        )


async def test_threshold_gates_undecayed_similarity_before_freshness(processing_tenant, chunk_store):
    conn, store = chunk_store
    kb_id = await _new_kb(processing_tenant)
    query = _unit(9)
    opposite = [-x for x in query]
    old = (datetime.now(timezone.utc) - timedelta(days=365)).isoformat()
    await _insert_chunks(
        conn,
        kb_id,
        [
            ("aged-relevant", "aged", {"modified_date": old}, query),
            ("unrelated", "unrelated", {"modified_date": old}, opposite),
        ],
    )

    results = await _search(
        kb_id, query, top_k=5, similarity_threshold=0.75, freshness_boost=True, freshness_half_life_days=30.0
    )

    assert [doc.id for doc in results] == ["aged-relevant"]
    assert results[0].metadata["score"] < 0.75


async def test_hybrid_keeps_a_keyword_only_match_under_a_high_semantic_threshold(processing_tenant, chunk_store):
    conn, store = chunk_store
    kb_id = await _new_kb(processing_tenant)
    query = _unit(11)
    await _insert_chunks(conn, kb_id, [("lexical", "manager approval policy", {}, _unit(12))])

    results = await _search(
        kb_id, query, query="manager approval", top_k=5, similarity_threshold=0.99, search_type="hybrid"
    )

    assert [(doc.id, doc.metadata["source"]) for doc in results] == [("lexical", "keyword")]


@pytest.mark.parametrize(("alpha", "source"), [(1.0, "semantic"), (0.0, "keyword")])
async def test_hybrid_with_a_zero_weight_branch_reports_only_the_weighted_source(
    processing_tenant, chunk_store, alpha, source
):
    conn, store = chunk_store
    kb_id = await _new_kb(processing_tenant)
    query = _unit(13)
    await _insert_chunks(conn, kb_id, [("both", "manager approval policy", {}, query)])

    results = await _search(
        kb_id, query, query="manager approval", top_k=5, similarity_threshold=0.0, search_type="hybrid", alpha=alpha
    )

    [doc] = results
    assert doc.metadata["source"] == source
    assert doc.metadata["fusion_sources"] == [source]


async def test_document_count_counts_this_kb_and_raises_on_a_query_error(processing_tenant, chunk_store):
    conn, store = chunk_store
    kb_id, other_kb = await _new_kb(processing_tenant), await _new_kb(processing_tenant)
    await _insert_chunks(conn, kb_id, [("a", "a", {}, _unit(1)), ("b", "b", {}, _unit(2))])
    await _insert_chunks(conn, other_kb, [("c", "c", {}, _unit(3))])

    assert await store(kb_id).document_count() == 2
    with pytest.raises(asyncpg.DataError):
        await store("not-a-kb-uuid").document_count()


async def test_stored_embeddings_are_read_by_chunk_id_across_kbs(processing_tenant, chunk_store):
    conn, _store = chunk_store
    kb_id, other_kb = await _new_kb(processing_tenant), await _new_kb(processing_tenant)
    await _insert_chunks(conn, kb_id, [("mine", "mine", {}, _unit(1))])
    await _insert_chunks(conn, other_kb, [("theirs", "theirs", {}, _unit(2))])

    embeddings = await fetch_chunk_embeddings(["mine", "theirs", "missing"])

    assert set(embeddings) == {"mine", "theirs"}
    assert embeddings["mine"] == pytest.approx(_unit(1), abs=1e-6)
    assert embeddings["theirs"] == pytest.approx(_unit(2), abs=1e-6)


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
