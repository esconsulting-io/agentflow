import pytest

from framework.tools.artifact_output import is_artifact_output


def test_is_artifact_output_accepts_the_explicit_contract() -> None:
    assert is_artifact_output(
        {
            "kind": "artifact_output",
            "artifact_id": "art_canvas_123",
            "artifact_type": "html_canvas",
            "title": "Renewal Snapshot",
        }
    )


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {},
        {"kind": "artifact_output", "artifact_id": "art_canvas_123"},
        {
            "kind": "artifact_output",
            "artifact_id": "art_canvas_123",
            "artifact_type": " html_canvas",
        },
        {
            "kind": "not_artifact_output",
            "artifact_id": "art_canvas_123",
            "artifact_type": "html_canvas",
        },
    ],
)
def test_is_artifact_output_rejects_incomplete_or_inexact_values(value: object) -> None:
    assert is_artifact_output(value) is False
