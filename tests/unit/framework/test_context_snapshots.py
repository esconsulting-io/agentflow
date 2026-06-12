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


def test_build_context_snapshot_map_includes_registered_agent_snapshots():
    root_snapshot = {"company_context": "<company_context>Root</company_context>"}
    child_snapshot = {"crm_context": "<crm_context>Child</crm_context>"}
    agent = SimpleNamespace(_db_agent_id="root-db-id", name="MainAgent")
    child_agent = SimpleNamespace(_db_agent_id="child-db-id", name="RecordsAgent")

    result = build_context_snapshot_map(
        agent,
        "root-fallback",
        root_snapshot,
        registered_agent_snapshots=[(child_agent, "child-fallback", child_snapshot)],
    )

    assert result["root-db-id"] == root_snapshot
    assert result["MainAgent"] == root_snapshot
    assert result["child-db-id"] == child_snapshot
    assert result["RecordsAgent"] == child_snapshot
    assert result["child-fallback"] == child_snapshot
    assert result["child-db-id"] is not result["RecordsAgent"]
    result["child-db-id"]["crm_context"] = "changed"
    assert result["RecordsAgent"]["crm_context"] == "<crm_context>Child</crm_context>"
