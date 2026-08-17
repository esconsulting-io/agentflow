from types import SimpleNamespace

import pytest

from framework.prompts.context_snapshots import build_context_snapshot_map

pytestmark = pytest.mark.unit


def test_build_context_snapshot_map_copies_dict_snapshot_per_key():
    snapshot = {"context": "snapshot"}
    agent = SimpleNamespace(_db_agent_id="agent-db-id", name="MainAgent")

    result = build_context_snapshot_map(agent, "fallback-id", snapshot)

    assert result == {
        "agent-db-id": {"context": "snapshot"},
        "MainAgent": {"context": "snapshot"},
        "fallback-id": {"context": "snapshot"},
    }
    assert result["agent-db-id"] is not result["MainAgent"]
    result["agent-db-id"]["context"] = "changed"
    assert result["MainAgent"]["context"] == "snapshot"
    assert snapshot == {"context": "snapshot"}
