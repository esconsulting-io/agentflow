from __future__ import annotations

import pytest

from framework.artifacts import normalize_artifact_state
from framework.artifacts.defaults import load_artifact_defaults

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]

load_artifact_defaults()


def test_draft_skill_state_accepts_stream_completion():
    normalized = normalize_artifact_state("draft_skill", {"stream_status": "complete"})

    assert normalized["stream_status"] == "complete"


def test_draft_artifact_renderer_state_accepts_saved_artifact():
    normalized = normalize_artifact_state(
        "draft_artifact_renderer",
        {
            "saved": True,
            "saved_at": "2026-07-15T12:00:00+00:00",
            "saved_artifact_id": "11111111-2222-3333-4444-555555555555",
        },
    )

    assert normalized["saved"] is True
    assert normalized["saved_artifact_id"] == "11111111-2222-3333-4444-555555555555"
