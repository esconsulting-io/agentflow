"""Diagram data must retain topology and fail before an invalid artifact is persisted."""

from copy import deepcopy
import json

import pytest

from framework.artifacts import Artifact
from framework.artifacts.custom_renderer import CustomArtifactDefinition
from framework.artifacts.specs import ArtifactContentValidationError
from framework.services.artifact_service import _validate_custom_content

pytestmark = [pytest.mark.unit, pytest.mark.fast]
SOURCE = '@surface process catalog=basic\n@root\n<Diagram id="flow" label="Release flow" graph="{{/flow}}" />'
GRAPH = {
    "nodes": [{"id": "review", "label": "Café, Québec"}, {"id": "release", "label": "東京", "description": "Publish."}],
    "edges": [{"id": "approve", "source": "review", "target": "release", "label": "Approved"}],
}


def diagram_spec() -> Artifact:
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": SOURCE, "catalog_id": "basic"}, "example_data": {"flow": GRAPH, "note": "QA"}}
    )
    return Artifact(
        id="diagram-catalog",
        name="custom_diagram",
        description="Process",
        label="Diagram",
        icon="description",
        body="",
        default_status="Draft",
        in_progress_status="",
        mdx_source=definition.mdx.source,
        example_data=definition.example_data,
    )


def test_diagram_preserves_exact_graph_with_optional_details_cycles_and_empty_state() -> None:
    spec = diagram_spec()
    graph = deepcopy(GRAPH)
    graph["nodes"][0]["tone"] = "positive"
    graph["edges"].extend(
        [
            {"id": "return", "source": "release", "target": "review", "label": "Revise"},
            {"id": "retry", "source": "review", "target": "review", "directed": False},
        ]
    )
    content = {"flow": graph, "note": "QA"}
    assert _validate_custom_content(spec, content) == content
    assert _validate_custom_content(spec, {"flow": {"nodes": [], "edges": []}, "note": "QA"}) == {
        "flow": {"nodes": [], "edges": []},
        "note": "QA",
    }


@pytest.mark.parametrize(
    "case",
    [
        "dangling",
        "duplicate_node",
        "duplicate_edge",
        "numeric_id",
        "blank_label",
        "null_description",
        "unknown_field",
        "unknown_tone",
        "node_limit",
        "edge_limit",
        "string_graph",
    ],
)
def test_invalid_diagram_cannot_pass_the_artifact_persistence_boundary(case: str) -> None:
    spec = diagram_spec()
    graph = deepcopy(GRAPH)
    if case == "dangling":
        graph["edges"][0]["target"] = "missing"
    elif case == "duplicate_node":
        graph["nodes"].append(deepcopy(graph["nodes"][0]))
    elif case == "duplicate_edge":
        graph["edges"].append(deepcopy(graph["edges"][0]))
    elif case == "numeric_id":
        graph["nodes"][0]["id"] = 1
        graph["edges"][0]["source"] = "1"
    elif case == "blank_label":
        graph["nodes"][0]["label"] = " "
    elif case == "null_description":
        graph["nodes"][0]["description"] = None
    elif case == "unknown_field":
        graph["nodes"][0]["onClick"] = "script"
    elif case == "unknown_tone":
        graph["nodes"][0]["tone"] = "green"
    elif case == "node_limit":
        graph["nodes"].extend({"id": f"node-{i}", "label": "Step"} for i in range(99))
    elif case == "edge_limit":
        graph["edges"] = [{"id": f"edge-{i}", "source": "review", "target": "release"} for i in range(201)]
    content = {"flow": json.dumps(graph) if case == "string_graph" else graph, "note": "QA"}
    with pytest.raises(ArtifactContentValidationError):
        _validate_custom_content(spec, content)


def test_diagram_example_owns_only_its_bound_graph_not_unrelated_data() -> None:
    with pytest.raises(ValueError, match="must be a string"):
        CustomArtifactDefinition.model_validate(
            {
                "mdx": {"source": SOURCE, "catalog_id": "basic"},
                "example_data": {"flow": GRAPH, "other": ["a", 2]},
            }
        )
    with pytest.raises(ArtifactContentValidationError) as rejected:
        _validate_custom_content(diagram_spec(), {"flow": GRAPH, "note": "QA", "unknown": True})
    assert "keys must match" in rejected.value.errors[0]["msg"]


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (' direction="sideways"', "Diagram.direction must be LR or TB"),
        (' direction="{{/direction}}"', "Diagram.direction must be LR or TB"),
        (' onclick="script"', "Diagram has unsupported attributes: onclick"),
    ],
)
def test_diagram_rejects_unknown_or_dynamic_presentation_attributes(change: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        CustomArtifactDefinition.model_validate(
            {
                "mdx": {"source": SOURCE.replace(" />", f"{change} />"), "catalog_id": "basic"},
                "example_data": {"flow": GRAPH, "direction": "LR"},
            }
        )


def test_diagram_rejects_children_instead_of_silently_dropping_them() -> None:
    with pytest.raises(ValueError, match="Diagram cannot contain child"):
        CustomArtifactDefinition.model_validate(
            {
                "mdx": {
                    "source": SOURCE.replace(" />", '><Text id="lost">Lost</Text></Diagram>'),
                    "catalog_id": "basic",
                },
                "example_data": {"flow": GRAPH},
            }
        )
