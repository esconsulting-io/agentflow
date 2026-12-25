from __future__ import annotations

import json

import pytest

from agentflow_core.execution.model_policy_snapshot import (
    RuntimeModelPolicyOverlay,
    require_runtime_model_policy_overlay,
)
from agentflow_core.job_admission import JobMetadata


def test_queued_projection_preserves_restrictions_and_explicit_unrestricted_scope() -> None:
    overlay = RuntimeModelPolicyOverlay(
        allowed_models=frozenset({"openai/gpt-5.4-mini", "openai/gpt-5.4"}),
        disabled_providers=frozenset({"xai"}),
        disabled_models=None,
    )
    metadata = json.loads(JobMetadata("sub_agent_async", model_policy_overlay=overlay).to_json())

    assert metadata["model_policy_overlay"] == {
        "allowed_models": ["openai/gpt-5.4", "openai/gpt-5.4-mini"],
        "disabled_providers": ["xai"],
        "disabled_models": None,
    }
    assert require_runtime_model_policy_overlay(metadata, owner="test job") == overlay
    assert require_runtime_model_policy_overlay({"model_policy_overlay": None}, owner="unrestricted test job") is None


def test_legacy_or_malformed_projection_fails_closed() -> None:
    with pytest.raises(ValueError, match="legacy queued work cannot run safely"):
        require_runtime_model_policy_overlay({}, owner="test job")
    with pytest.raises(ValueError, match="Missing model_policy_overlay fields"):
        require_runtime_model_policy_overlay({"model_policy_overlay": {"allowed_models": []}}, owner="test job")
    with pytest.raises(ValueError, match=r"allowed_models\[1\] must be a non-empty string"):
        require_runtime_model_policy_overlay(
            {
                "model_policy_overlay": {
                    "allowed_models": ["openai/gpt-5.4", 7],
                    "disabled_providers": None,
                    "disabled_models": None,
                }
            },
            owner="test job",
        )


def test_job_metadata_rejects_untyped_policy_projection() -> None:
    with pytest.raises(TypeError, match="RuntimeModelPolicyOverlay or None"):
        JobMetadata("sub_agent_async", model_policy_overlay={"allowed_models": []}).to_json()  # type: ignore[arg-type]

    assert "model_policy_overlay" not in json.loads(JobMetadata("kb_ingest").to_json())
