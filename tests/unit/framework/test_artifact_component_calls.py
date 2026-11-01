"""Calls must use saved inputs and update only the selected result binding."""

import copy
import hashlib
import json

import pytest

from framework.artifacts.custom_renderer import CustomArtifactDefinition
from framework.artifacts.custom_requests import (
    AGENT_CALL_PATH,
    ArtifactComponentCall,
    content_with_call_result,
    prepare_agent_call,
)
from framework.database.base import ArtifactContentConflict

pytestmark = pytest.mark.unit
CALL = "/lookup/{artifact_id}"
BUTTON = '<Button id="lookup" label="Look up" call="/lookup/{artifact_id}" input="{{/query}}" result="{{/answer}}" />'


def target(source, **extra):
    return ArtifactComponentCall.model_validate(
        {
            "componentId": "lookup",
            "definitionHash": hashlib.sha256(source.encode()).hexdigest(),
            "expectedUpdatedAt": "2026-10-19T15:00:00+00:00",
            "eventId": "intent-1",
            **extra,
        }
    )


def test_call_works_without_map_and_preserves_structured_results():
    source = "@surface example catalog=basic\n@root\n" + BUTTON
    content = {"query": {"company": "Example"}, "answer": {"status": "pending"}}
    CustomArtifactDefinition.model_validate({"mdx": {"source": source, "catalog_id": "basic"}, "example_data": content})
    inputs, path = target(source).resolve(source, content, call=CALL)
    assert inputs == {"company": "Example"}
    assert path == ("answer",)
    assert content_with_call_result(content, path, {"status": "done"}) == {
        "query": {"company": "Example"},
        "answer": {"status": "done"},
    }
    assert content["answer"] == {"status": "pending"}
    with pytest.raises(ValueError, match="requested call"):
        target(source).resolve(source, content, call="/other/{artifact_id}")
    with pytest.raises(ArtifactContentConflict, match="action changed"):
        target(source, definitionHash="0" * 64).resolve(source, content, call=CALL)


@pytest.mark.parametrize("attribute,inline_data", [("input", True), ("result", True), ("result", False)])
def test_publishing_call_requires_input_and_result_in_persisted_data(attribute, inline_data):
    missing = "query" if attribute == "input" else "answer"
    content = {"query": {"company": "Example"}, "answer": ""}
    value = content.pop(missing)
    data = "@data\n" + json.dumps({missing: value}) + "\n" if inline_data else ""
    source = f"@surface example catalog=basic\n{data}@root\n{BUTTON}"
    with pytest.raises(ValueError, match=f"Button.{attribute} must bind data from example_data and runtime content"):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": content}
        )
    if inline_data:
        with pytest.raises(
            ValueError, match=f"Button.{attribute} must bind data from example_data and runtime content"
        ):
            target(source).resolve(source, content, call=CALL)


def test_scoped_call_and_form_target_exact_location_and_result():
    source = """@surface map catalog=basic
@root
<Map id="map" markers="{{/places}}">
  <Form id="question-form" title="Analysis">
    <Input id="question" type="textarea" label="Question" required="true" />
    <Button id="lookup" label="Analyze" call="/lookup/{artifact_id}"
      input="{{/point.query}}" result="{{/point.answer}}" />
  </Form>
</Map>"""
    content = {
        "places": [
            {"id": "one", "lat": 1, "lng": 2, "details": {"query": {"location": "One"}, "answer": ""}},
            {"id": "two", "lat": 3, "lng": 4, "details": {"query": {"location": "Two"}, "answer": ""}},
        ]
    }
    original = copy.deepcopy(content)
    CustomArtifactDefinition.model_validate({"mdx": {"source": source, "catalog_id": "basic"}, "example_data": content})
    inputs, path = target(source, contextPath=["places", 1, "details"]).resolve(source, content, call=CALL)
    assert inputs == {"location": "Two"}
    updated = content_with_call_result(content, path, "Second answer")
    assert updated["places"][0] == original["places"][0]
    assert updated["places"][1]["details"]["answer"] == "Second answer"
    assert content == original
    agent_source = source.replace(CALL, AGENT_CALL_PATH)
    submission = target(agent_source, contextPath=["places", 1, "details"], values={"question": "Explain this place"})
    prepared, revision = prepare_agent_call(agent_source, content, submission.model_dump(by_alias=True))
    assert prepared["result_path"] == ["places", 1, "details", "answer"]
    assert prepared["input"] == {"location": "Two"}
    assert prepared["values"] == {"question": "Explain this place"}
    assert revision == submission.expected_updated_at
    with pytest.raises(ValueError, match="required"):
        prepare_agent_call(agent_source, content, {**submission.model_dump(by_alias=True), "values": {"question": ""}})
    with pytest.raises(ValueError, match="selected context"):
        target(source, contextPath=["places", 4, "details"]).resolve(source, content, call=CALL)
