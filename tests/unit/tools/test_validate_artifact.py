"""Regression coverage for the custom artifact authoring preflight."""

import pytest

from framework.artifacts import normalize_artifact_content
from framework.streaming.artifact_parsers import parse_artifact_xml
from tools.internal.validate_artifact import validate_artifact

pytestmark = pytest.mark.unit


def _definition(source: str | None = None) -> dict:
    return {
        "mdx": {
            "catalog_id": "basic",
            "source": (
                source
                if source is not None
                else '@surface account-snapshot catalog=basic\n\n@root\n<Column id="root">\n'
                '  <Text id="health">{{/health}}</Text>\n'
                "</Column>"
            ),
        },
        "example_data": {"health": "healthy"},
    }


def test_tool_schema_accepts_the_complete_definition_as_structured_json() -> None:
    parameters = validate_artifact.get().get_tool_definition()["function"]["parameters"]

    assert parameters["required"] == ["definition"]
    assert parameters["properties"]["definition"]["type"] == "object"


def test_valid_definition_round_trips_through_the_server_artifact_parser() -> None:
    candidate = _definition()

    result = validate_artifact(candidate)
    assert result["valid"] is True

    artifact_xml = f"<draft_artifact_renderer>{result['artifact_body_json']}</draft_artifact_renderer>"
    parsed = parse_artifact_xml("draft_artifact_renderer", artifact_xml)

    assert normalize_artifact_content("draft_artifact_renderer", parsed) == candidate
    assert result["visual_rendering"] == "not_run"


def test_schema_error_identifies_misplaced_catalog_id_before_emission() -> None:
    candidate = _definition()
    candidate["catalog_id"] = candidate["mdx"].pop("catalog_id")

    result = validate_artifact(candidate)

    assert result["valid"] is False
    assert {error["path"] for error in result["errors"]} == {"mdx.catalog_id", "catalog_id"}


def test_double_escaped_newlines_are_rejected_with_a_correction_detail() -> None:
    candidate = _definition(source=_definition()["mdx"]["source"].replace("\n", "\\n"))

    result = validate_artifact(candidate)

    assert result["valid"] is False
    assert "directives" in result["errors"][0]["message"]


def test_validation_errors_do_not_echo_the_full_definition() -> None:
    candidate = _definition(source="private content")

    result = validate_artifact(candidate)

    assert result["valid"] is False
    assert "private content" not in str(result)
