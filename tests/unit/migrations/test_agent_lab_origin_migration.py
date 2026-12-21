from __future__ import annotations

import importlib

import pytest


def test_downgrade_fails_closed_for_lossy_metadata_rewrite() -> None:
    migration = importlib.reload(
        importlib.import_module("agentflow_core.migrations.versions.0203_collapse_legacy_agent_lab_lane_origin")
    )

    with pytest.raises(RuntimeError, match="cannot be downgraded"):
        migration.downgrade()
