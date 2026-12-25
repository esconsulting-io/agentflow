from __future__ import annotations

import pytest

from agentflow_core.knowledge.metadata_filters import compile_metadata_filters


@pytest.mark.protected_behavior("security-0502")
def test_pgvector_rejects_unknown_metadata_operator_for_direct_calls() -> None:
    # `$foo` is not a real op; this guards the future-proofing contract that
    # genuinely-unknown ops still raise (range + membership ops are accepted).
    with pytest.raises(ValueError, match="Unsupported metadata filter operator"):
        compile_metadata_filters({"region": {"$foo": "EU"}})
