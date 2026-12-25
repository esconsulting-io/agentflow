import json
from pathlib import Path

from pydantic import ValidationError
import pytest

from agentflow_core.artifacts.progress import ArtifactProgress, ArtifactResultDelta
from agentflow_core.live_content import get_live_stream_content_type, validate_live_stream_content_type
from agentflow_core.tools.progress import ToolProgress, ToolResultDelta

ENVIRONMENT_PATH = Path(__file__).resolve().parents[2] / "fixtures" / "live_stream_contract.json"


def test_live_stream_contract_fixture_uses_supported_content_types() -> None:
    contract = json.loads(ENVIRONMENT_PATH.read_text(encoding="utf-8"))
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


@pytest.mark.parametrize("model", [ArtifactProgress, ArtifactResultDelta])
def test_artifact_live_models_reject_presentation_metadata(model) -> None:
    payload = {
        "artifact_id": "art_1",
        "artifact_type": "report",
        "presentation_kind": "artifact_output",
    }
    if model is ArtifactResultDelta:
        payload.update(conversation_id="conv_1", content={})
    else:
        payload["phase"] = "writing"
    with pytest.raises(ValidationError, match="presentation_kind"):
        model(**payload)


@pytest.mark.parametrize("content_type", ["artifact_progress", "artifact_result_delta"])
def test_raw_artifact_live_payloads_reject_presentation_metadata(content_type: str) -> None:
    payload = {
        "type": content_type,
        "artifact_id": "art_1",
        "artifact_type": "report",
        "presentation_kind": "artifact_output",
    }

    assert get_live_stream_content_type(payload) == content_type
    with pytest.raises(ValueError, match="presentation_kind"):
        validate_live_stream_content_type(payload)


@pytest.mark.parametrize("missing_field", ["conversation_id", "content"])
def test_raw_artifact_result_delta_requires_cache_fields(missing_field: str) -> None:
    payload = {
        "type": "artifact_result_delta",
        "artifact_id": "art_1",
        "artifact_type": "report",
        "conversation_id": "conv_1",
        "content": {},
    }
    del payload[missing_field]

    with pytest.raises(ValidationError, match=missing_field):
        validate_live_stream_content_type(payload)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("artifact_id", "not_an_artifact"),
        ("artifact_type", "Invalid-Type"),
        ("artifact_type", "a" * 65),
        ("conversation_id", ""),
    ],
)
def test_artifact_result_delta_rejects_invalid_identity(field: str, value: str) -> None:
    payload = {
        "type": "artifact_result_delta",
        "artifact_id": "art_1",
        "artifact_type": "report",
        "conversation_id": "conv_1",
        "content": {},
        field: value,
    }

    with pytest.raises(ValidationError, match=field):
        ArtifactResultDelta.model_validate(payload)


@pytest.mark.parametrize(
    ("field", "value"),
    [("artifact_id", "invalid"), ("artifact_type", "Invalid-Type")],
)
def test_artifact_progress_rejects_invalid_identity(field: str, value: str) -> None:
    payload = {
        "type": "artifact_progress",
        "artifact_id": "art_1",
        "artifact_type": "report",
        "phase": "writing",
        field: value,
    }

    with pytest.raises(ValidationError, match=field):
        ArtifactProgress.model_validate(payload)
