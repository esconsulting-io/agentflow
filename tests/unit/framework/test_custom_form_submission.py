"""Protect the saved form declaration as the authority for submitted values."""

import hashlib

from pydantic import ValidationError
import pytest

from framework.artifacts.custom_forms import prepare_form_submission
from framework.artifacts.custom_renderer import CustomArtifactDefinition
from framework.database.base import ArtifactContentConflict

pytestmark = pytest.mark.unit

SOURCE = """@surface review catalog=basic
@root
<Form id="review" title="Project review" submit_label="Send response">
  <Grid id="fields" columns="2">
    <Input id="summary" type="text" label="Summary" required="true" max_length="80" initial="{{/initial_summary}}" />
    <Input id="score" type="number" label="Score" min="0" max="5" step="0.25" />
    <Input id="region" type="select" label="Region" required="true"
      options='[{"value":"n","label":"North"},{"value":"s","label":"South"}]' />
    <Input id="followup" type="checkbox" label="Follow up" />
    <Input id="notes" type="textarea" label="Notes" />
  </Grid>
</Form>"""
DATA = {"initial_summary": ""}
VALUES = {"summary": "Café, North", "score": 1.25, "region": "n", "followup": False, "notes": "Line 1\nLine 2"}


def submission(**overrides):
    return {
        "formId": "review",
        "definitionHash": hashlib.sha256(SOURCE.encode()).hexdigest(),
        "expectedUpdatedAt": "2026-10-15T18:00:00+00:00",
        "values": dict(VALUES),
        **overrides,
    }


def test_saved_form_derives_labels_and_preserves_exact_typed_responses():
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": SOURCE, "catalog_id": "basic"}, "example_data": DATA}
    )
    result = prepare_form_submission(definition.mdx.source, DATA, submission())

    assert result.expected_updated_at == "2026-10-15T18:00:00+00:00"
    assert result.summary == {
        "form_id": "review",
        "title": "Project review",
        "responses": [
            {"input_id": "summary", "label": "Summary", "value": "Café, North"},
            {"input_id": "score", "label": "Score", "value": 1.25},
            {"input_id": "region", "label": "Region", "value": "n", "display_value": "North"},
            {"input_id": "followup", "label": "Follow up", "value": False},
            {"input_id": "notes", "label": "Notes", "value": "Line 1\nLine 2"},
        ],
    }
    assert (
        prepare_form_submission(SOURCE, DATA, submission(values={**VALUES, "score": None})).summary["responses"][1][
            "value"
        ]
        is None
    )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("summary", "  ", "required"),
        ("summary", "x" * 81, "exceeds"),
        ("score", "1.25", "finite number"),
        ("score", True, "finite number"),
        ("score", 6, "maximum"),
        ("score", 1.1, "align"),
        ("region", "unknown", "declared option"),
        ("region", None, "string"),
        ("followup", "false", "boolean"),
        ("notes", {"unexpected": "object"}, "string"),
    ],
)
def test_form_rejects_invalid_responses_without_coercion(field, value, message):
    with pytest.raises(ValueError, match=message):
        prepare_form_submission(SOURCE, DATA, submission(values={**VALUES, field: value}))


@pytest.mark.parametrize(
    "values", [{**VALUES, "admin": True}, {key: value for key, value in VALUES.items() if key != "notes"}]
)
def test_form_requires_exact_declared_input_set(values):
    with pytest.raises(ValueError, match="exactly the declared"):
        prepare_form_submission(SOURCE, DATA, submission(values=values))


def test_form_rejects_stale_definition_and_client_supplied_question_metadata():
    with pytest.raises(ArtifactContentConflict, match="form changed"):
        prepare_form_submission(SOURCE, DATA, submission(definitionHash="0" * 64))
    with pytest.raises(ValidationError, match="Extra inputs"):
        prepare_form_submission(SOURCE, DATA, submission(title="Spoofed question"))
    with pytest.raises(ValueError, match="does not declare"):
        prepare_form_submission(SOURCE, DATA, submission(formId="other"))


@pytest.mark.parametrize(
    ("root", "message"),
    [
        ('<Input id="answer" type="text" label="Answer" />', "inside a Form"),
        ('<Form id="empty" title="Empty"><Text id="note">No fields</Text></Form>', "at least one Input"),
        (
            '<Form id="outer" title="Outer"><Form id="inner" title="Inner">'
            '<Input id="answer" type="text" label="Answer" /></Form></Form>',
            "cannot be nested",
        ),
        (
            '<Form id="form" title="Review"><Input id="answer" type="text" label="Answer">'
            '<Text id="note">Child</Text></Input></Form>',
            "cannot contain child",
        ),
        (
            '<Form id="form" title="Review"><Input id="answer" type="button" label="Run" /></Form>',
            "Input.type",
        ),
        (
            '<Form id="form" title="Review" on_submit="run_tool">'
            '<Input id="answer" type="text" label="Answer" /></Form>',
            "unsupported attributes",
        ),
    ],
)
def test_invalid_form_structure_and_execution_props_are_rejected_before_saving(root, message):
    with pytest.raises(ValidationError, match=message):
        CustomArtifactDefinition.model_validate(
            {
                "mdx": {"source": f"@surface review catalog=basic\n@root\n{root}", "catalog_id": "basic"},
                "example_data": {},
            }
        )
