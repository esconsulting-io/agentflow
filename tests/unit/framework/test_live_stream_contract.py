import json
from pathlib import Path

from framework.tools.progress import (
    ArtifactProgress,
    ArtifactResultDelta,
    ToolProgress,
    ToolResultDelta,
    get_live_stream_content_type,
)

FIXTURE_PATH = Path(__file__).resolve().parents[2] / "fixtures" / "live_stream_contract.json"


def test_live_stream_contract_fixture_uses_supported_content_types() -> None:
    contract = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    live_deltas = [
        event
        for event in contract["events"]
        if event["type"] == "delta" and get_live_stream_content_type(event.get("content"))
    ]

    assert [event["content"]["type"] for event in live_deltas] == contract["expectedLiveContentTypes"]

    model_by_type = {
        "tool_progress": ToolProgress,
        "tool_result_delta": ToolResultDelta,
        "artifact_progress": ArtifactProgress,
        "artifact_result_delta": ArtifactResultDelta,
    }
    for event in live_deltas:
        content_type = event["content"]["type"]
        model_by_type[content_type].model_validate(event["content"])
        assert event["metadata"]["content_type"] == content_type
        assert event["metadata"]["live_output"] is True
