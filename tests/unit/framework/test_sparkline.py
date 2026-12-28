"""Only in-sentence trends need an accessible title and enough points to draw a line."""

import json

from pydantic import ValidationError
import pytest

from agentflow_core.artifacts.inline_visuals import SparklineContent
from agentflow_core.streaming.artifact_parsers import parse_artifact_xml

INLINE = {
    "variant": "inline",
    "title": "Daily orders",
    "values": [8, 0],
}


def test_sparkline_authoring_preserves_snapshot_and_legacy_shape() -> None:
    for payload in (INLINE, {"values": [0]}, {"variant": "standalone", "values": [0, 0]}):
        parsed = parse_artifact_xml("sparkline", f"<sparkline>{json.dumps(payload)}</sparkline>")
        saved = SparklineContent.model_validate(parsed)
        assert saved.model_dump(exclude_unset=True) == payload
        assert saved.variant == payload.get("variant", "standalone")


@pytest.mark.parametrize(
    "override",
    [
        {"variant": "panel"},
        {"title": " "},
        {"title": None},
        {"values": [1]},
        {"values": [True, 1]},
        {"values": ["2", 3]},
    ],
)
def test_invalid_inline_trends_are_rejected(override: dict) -> None:
    with pytest.raises(ValidationError):
        SparklineContent.model_validate({**INLINE, **override})
