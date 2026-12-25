"""Archival recall fusion; PostgreSQL recall tests own ranking, scope and expiry."""

from datetime import datetime

from agentflow_core.memory.recall import MemoryRecallMatch, fuse_archival_matches


def _match(memory_id: str, content: str, score: float, *, scope: str = "user", agent_id: str | None = None):
    return MemoryRecallMatch(
        id=memory_id,
        scope=scope,
        agent_id=agent_id,
        kind="archival",
        content=content,
        score=score,
        updated_at=datetime(2026, 1, 1),
    )


def test_fuse_archival_matches_ranks_branch_overlap_first():
    semantic = [_match("a", "alpha", 0.9), _match("b", "beta", 0.5)]
    keyword = [_match("a", "alpha", 0.3), _match("c", "gamma", 0.8)]

    fused = fuse_archival_matches(semantic, keyword, limit=10)

    ids = [match.id for match in fused]
    assert ids[0] == "a"  # present in both branches → highest RRF score
    assert set(ids) == {"a", "b", "c"}
    assert all(match.kind == "archival" for match in fused)


def test_fuse_archival_matches_preserves_canonical_fields_and_truncates():
    semantic = [_match("a", "alpha", 0.9, scope="agent", agent_id="agent-x")]
    keyword = [_match("a", "alpha", 0.3, scope="agent", agent_id="agent-x"), _match("b", "beta", 0.8)]

    fused = fuse_archival_matches(semantic, keyword, limit=1)

    assert len(fused) == 1
    top = fused[0]
    assert (top.id, top.scope, top.agent_id, top.content) == ("a", "agent", "agent-x", "alpha")


def test_fuse_archival_matches_empty_branches_return_empty():
    assert fuse_archival_matches([], [], limit=10) == []
