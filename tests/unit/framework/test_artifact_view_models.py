"""Viewer receipt sizes are bounded before storage or tool-result publication."""

from uuid import uuid4

from pydantic import ValidationError
import pytest

from agentflow_core.artifacts.view_models import ViewReceipt


@pytest.mark.parametrize("status", ["applied", "failed", "unavailable", "superseded"])
def test_receipts_reject_large_nested_unicode_observations_for_every_outcome(status):
    receipt = {
        "viewer_id": str(uuid4()),
        "token": "a" * 32,
        "outcome": {
            "status": status,
            "observed": {"selected_point_id": "tokyo"},
        },
    }
    assert ViewReceipt.model_validate(receipt).outcome.observed == {"selected_point_id": "tokyo"}
    receipt["outcome"]["observed"] = {"nested": {"note": "東" * 6000}}
    with pytest.raises(ValidationError, match="Observed artifact view state exceeds 16 KiB"):
        ViewReceipt.model_validate(receipt)
