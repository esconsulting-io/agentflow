from __future__ import annotations

import pytest

from framework.knowledge.vectordb.pgvector_db import PGVectorDB

pytestmark = pytest.mark.unit


def test_pgvector_rejects_unknown_metadata_operator_for_direct_calls() -> None:
    pgvector = PGVectorDB(dsn="postgresql://test", kb_id="kb_1")

    # `$foo` is not a real op; this guards the future-proofing contract that
    # genuinely-unknown ops still raise (range + membership ops are accepted).
    with pytest.raises(ValueError, match="Unsupported metadata filter operator"):
        pgvector._compile_filters({"region": {"$foo": "EU"}})
