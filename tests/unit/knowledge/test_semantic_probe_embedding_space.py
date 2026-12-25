"""Every KB semantic ANN probe is confined to its embedding space (audit CQ-098)."""

import re

from agentflow_core.knowledge.vectordb import pgvector_db
from agentflow_core.knowledge.vectordb.pgvector_db import ChunkSearchTarget


def _target(kb_id: str, space: str) -> ChunkSearchTarget:
    return ChunkSearchTarget(
        kb_id=kb_id,
        embedding_space=space,
        query_embeddings=([1.0, 0.0, 0.0],),
        vector_fields=("description",),
        title_alpha=0.3,
        field_alphas={"description": 0.3},
        denied_resource_ids=(),
    )


def test_each_probe_filters_on_the_space_it_ranks_by_distance():
    """Fails when a probe can rank a chunk stored under another embedding model by its distance to this query."""
    targets = [
        _target("00000000-0000-0000-0000-000000000001", "openai/text-embedding-3-large"),
        _target("00000000-0000-0000-0000-000000000002", "openai/text-embedding-3-large"),
    ]
    binds = pgvector_db._SqlBinds()
    sql, probe_count = pgvector_db._semantic_chunk_cte(
        "semantic_0_0",
        targets,
        0,
        weights={target.kb_id: pgvector_db._vector_column_weights(target) for target in targets},
        filters="true",
        candidates=64,
        limit=5,
        field_probe_budget=4,
        binds=binds,
    )

    probes = re.findall(r"\(SELECT id FROM kb_documents WHERE .*? LIMIT \$\d+\)", sql)
    assert len(probes) == probe_count >= 2
    space_placeholders = {re.search(r"embedding_model = (\$\d+)", probe).group(1) for probe in probes}
    assert len(space_placeholders) == 1
    (placeholder,) = space_placeholders
    assert binds.params[int(placeholder[1:]) - 1] == "openai/text-embedding-3-large"
