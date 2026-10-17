"""Protect board data loss: invalid lane references must never silently disappear."""

import json

from pydantic import JsonValue
import pytest

from framework.artifacts.custom_renderer import (
    CustomArtifactDefinition,
    validate_custom_artifact_component_data,
    validate_custom_artifact_runtime_data,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]
COLUMNS = [{"id": "todo", "title": "To do"}, {"id": "done", "title": "Done"}]
SOURCE = (
    '@surface board catalog=basic\n@root\n<Kanban id="board" label="Delivery" '
    f"columns='{json.dumps(COLUMNS)}' rows=\"{{{{/cards}}}}\" />"
)
CARD = {"id": "one", "title": "Café, Québec", "column": "todo", "description": "Line 1\nLine 2"}


@pytest.mark.parametrize("empty_example", [False, True])
def test_board_definition_and_runtime_preserve_supplied_cards_and_empty_lanes(empty_example: bool) -> None:
    simple = {"id": "two", "title": "東京", "column": "done", "owner": "Operations"}
    example = {"cards": [] if empty_example else [CARD, simple], "caption": "Delivery"}
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": SOURCE, "catalog_id": "basic"}, "example_data": example}
    )
    assert definition.example_data == example
    for cards in ([simple, CARD], []):
        validate_custom_artifact_runtime_data(example, {"cards": cards, "caption": "Updated"}, mdx_source=SOURCE)
    for content, message in [
        ({"cards": [{**CARD, "column": "missing"}], "caption": "Delivery"}, "must match a declared column"),
        ({"cards": [{**CARD, "unexpected": "value"}], "caption": "Delivery"}, "unsupported fields"),
        ({"cards": [], "caption": 1}, "must be a string"),
        ({"cards": []}, "missing: caption"),
    ]:
        with pytest.raises(ValueError, match=message):
            validate_custom_artifact_runtime_data(example, content, mdx_source=SOURCE)


@pytest.mark.parametrize(
    ("cards", "error"),
    [
        ([{**CARD, "column": "missing"}], "must match a declared column"),
        ([CARD, CARD], "identities must be unique"),
        ([{**CARD, "id": 1}], "nonempty string"),
        ([{**CARD, "owner": None}], "nonempty string"),
        ([{**CARD, "onClick": "alert(1)"}], "unsupported fields"),
        ([{**CARD, "id": str(i)} for i in range(201)], "more than 200"),
    ],
)
def test_board_rejects_invalid_card_contracts(cards: JsonValue, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        validate_custom_artifact_component_data(SOURCE, {"cards": cards})


@pytest.mark.parametrize("columns", [[], COLUMNS * 2, [{"id": "todo", "title": "To do", "extra": True}]])
def test_board_rejects_ambiguous_or_empty_lane_definitions(columns: list[dict[str, JsonValue]]) -> None:
    source = SOURCE.replace(json.dumps(COLUMNS), json.dumps(columns))
    with pytest.raises(ValueError, match="Kanban.column"):
        validate_custom_artifact_component_data(source, {"cards": [CARD]})


def test_board_rejects_children_instead_of_dropping_them() -> None:
    source = SOURCE.replace(" />", '><Text id="lost">Hidden task</Text></Kanban>')
    with pytest.raises(ValueError, match="Kanban cannot contain child"):
        validate_custom_artifact_component_data(source, {"cards": [CARD]})
