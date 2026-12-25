"""KB semantic search caps its ANN probes (audit CQ-099)."""

from agentflow_core.config.settings import settings
from agentflow_core.knowledge.vectordb import pgvector_db
from agentflow_core.knowledge.vectordb.pgvector_db import ChunkSearchTarget


def _target(field_alphas: dict[str, float]) -> ChunkSearchTarget:
    return ChunkSearchTarget(
        kb_id="00000000-0000-0000-0000-000000000001",
        embedding_space="test-model",
        query_embeddings=([1.0, 0.0, 0.0],),
        vector_fields=tuple(field_alphas),
        title_alpha=0.3,
        field_alphas=field_alphas,
        denied_resource_ids=(),
    )


def _probes(target: ChunkSearchTarget, budget: int) -> tuple[str, int]:
    return pgvector_db._semantic_chunk_cte(
        "semantic_0_0",
        [target],
        0,
        weights={target.kb_id: pgvector_db._vector_column_weights(target)},
        filters="true",
        candidates=64,
        limit=5,
        field_probe_budget=budget,
        binds=pgvector_db._SqlBinds(),
    )


def test_field_probes_beyond_the_budget_are_dropped_lightest_first(monkeypatch):
    """Fails when every weighted field gets its own probe however many lists the statement fans out into."""
    monkeypatch.setattr(settings, "PGVECTOR_FIELD_PROBE_MIN_WEIGHT", 0.01)
    target = _target({"description": 0.3, "context": 0.1})
    weights = pgvector_db._vector_column_weights(target)
    probed_fields = [column for column in weights if column != "embedding" and weights[column] >= 0.01]
    assert len(probed_fields) >= 2

    full_sql, full = _probes(target, budget=len(probed_fields))
    capped_sql, capped = _probes(target, budget=1)
    body_only_sql, body_only = _probes(target, budget=0)

    assert (full, capped, body_only) == (1 + len(probed_fields), 2, 1)
    heaviest = max(probed_fields, key=lambda column: weights[column])
    assert f"ORDER BY {heaviest} <=>" in capped_sql
    assert "ORDER BY embedding <=>" in body_only_sql
