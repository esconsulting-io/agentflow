from __future__ import annotations

from pydantic import ValidationError
import pytest

from framework.artifacts import normalize_artifact_content
from framework.artifacts.custom_renderer import (
    CustomArtifactAuthoringContext,
    CustomArtifactDefinition,
    CustomArtifactDraftContent,
    enum_bound_data_keys,
    validate_custom_artifact_runtime_data,
)
from framework.artifacts.legacy_custom_renderer import validate_legacy_custom_artifact_content

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _source(*, interpolation: str = "/health") -> str:
    return (
        "@surface account-snapshot catalog=basic\n\n"
        "@root\n"
        '<Column id="root">\n'
        f'  <Text id="health">{{{{{interpolation}}}}}</Text>\n'
        "</Column>"
    )


def test_definition_accepts_strict_basic_catalog_document() -> None:
    definition = CustomArtifactDefinition.model_validate(
        {
            "mdx": {"source": _source(), "catalog_id": "basic"},
            "example_data": {"health": "healthy"},
        }
    )

    assert definition.example_data == {"health": "healthy"}


def test_authoring_context_defaults_to_available() -> None:
    context = CustomArtifactAuthoringContext(label="Renewal", description="Show renewal health.")
    assert context.model_dump() == {
        "label": "Renewal",
        "description": "Show renewal health.",
        "available": True,
    }


def test_definition_accepts_trailing_newline_from_multiline_json_source() -> None:
    definition = CustomArtifactDefinition.model_validate(
        {
            "mdx": {"source": f"{_source()}\n", "catalog_id": "basic"},
            "example_data": {"health": "healthy"},
        }
    )

    assert definition.mdx.source.endswith("\n")


def test_definition_allows_literal_angle_brackets_in_text() -> None:
    source = _source().replace("{{/health}}", "A > B and x < 3")

    definition = CustomArtifactDefinition.model_validate(
        {
            "mdx": {"source": source, "catalog_id": "basic"},
            "example_data": {"health": "healthy"},
        }
    )

    assert "A > B and x < 3" in definition.mdx.source


def test_definition_allows_explicit_null_example_value() -> None:
    definition = CustomArtifactDefinition.model_validate(
        {
            "mdx": {"source": _source(), "catalog_id": "basic"},
            "example_data": {"health": None},
        }
    )

    assert definition.example_data == {"health": None}


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ('@root\n<Text id="root">hello</Text>', "directives"),
        (_source().replace("@surface account-snapshot", "@surface"), "surface"),
        (_source().replace("catalog=basic", "catalog=unknown"), "only catalog=basic"),
        (_source().replace("Text", "Script"), "not in the basic catalog"),
        (_source().replace('id="health"', 'id="root"'), "duplicated"),
        (_source(interpolation="/missing"), "missing example data"),
        (_source().replace("@root", "@root basic"), "@root must not declare arguments"),
    ],
)
def test_definition_rejects_malformed_or_unresolvable_source(source: str, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"health": "healthy"}}
        )


def test_definition_rejects_noncanonical_interpolation_paths() -> None:
    for interpolation in ("health", "/health/extra"):
        with pytest.raises(ValidationError, match="missing example data"):
            CustomArtifactDefinition.model_validate(
                {
                    "mdx": {"source": _source(interpolation=interpolation), "catalog_id": "basic"},
                    "example_data": {"health": "healthy"},
                }
            )


def test_definition_rejects_unsupported_components() -> None:
    source = _source().replace(
        '  <Text id="health">{{/health}}</Text>',
        '  <Marker id="marker" />',
    )
    with pytest.raises(ValidationError, match="not in the basic catalog"):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"health": "healthy"}}
        )


def test_definition_rejects_unknown_contract_fields() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        CustomArtifactDefinition.model_validate(
            {
                "mdx": {"source": _source(), "catalog_id": "basic"},
                "example_data": {"health": "healthy"},
                "renderer": "client-owned",
            }
        )


@pytest.mark.parametrize(
    "example_data",
    [
        {"health": "ok", "items": []},
        {"health": "ok", "items": ["one", "two"]},
        {"health": "ok", "score": float("inf")},
    ],
)
def test_definition_rejects_ambiguous_or_non_finite_example_data(example_data: dict) -> None:
    with pytest.raises(ValidationError):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": _source(), "catalog_id": "basic"}, "example_data": example_data}
        )


def test_definition_rejects_the_retired_inline_data_block() -> None:
    source = _source().replace("@root\n", '@data\n{"health":"healthy"}\n\n@root\n')

    with pytest.raises(ValidationError, match="exactly @surface then @root"):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"health": "healthy"}}
        )


def test_definition_rejects_one_key_bound_to_conflicting_attribute_enums() -> None:
    source = (
        "@surface account-snapshot catalog=basic\n\n"
        "@root\n"
        '<Column id="root" gap="{{/health}}">\n'
        '  <Text id="health" tone="{{/health}}">ok</Text>\n'
        "</Column>"
    )

    with pytest.raises(ValidationError, match="bound to attributes with no common allowed values"):
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"health": "warning"}}
        )


def test_definition_accepts_one_key_bound_to_the_same_attribute_twice() -> None:
    source = (
        "@surface account-snapshot catalog=basic\n\n"
        "@root\n"
        '<Column id="root">\n'
        '  <Text id="first" tone="{{/health}}">ok</Text>\n'
        '  <Text id="second" tone="{{/health}}">ok</Text>\n'
        "</Column>"
    )

    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"health": "warning"}}
    )

    assert enum_bound_data_keys(definition.mdx.source) == {
        "health": ("neutral", "positive", "warning", "critical", "info")
    }


def test_runtime_data_requires_exact_recursive_shape_and_types() -> None:
    example = {"health": "healthy", "score": 1, "tags": ["renewal"], "metadata": {"active": True}}

    validate_custom_artifact_runtime_data(
        example,
        {"health": "at-risk", "score": 2.5, "tags": ["priority"], "metadata": {"active": False}},
    )
    with pytest.raises(ValueError, match="unknown: extra"):
        validate_custom_artifact_runtime_data(example, {**example, "extra": "no"})
    with pytest.raises(ValueError, match="score must be a finite number"):
        validate_custom_artifact_runtime_data(example, {**example, "score": True})


def test_legacy_runtime_validation_remains_available() -> None:
    render_spec = {
        "version": 1,
        "sections": [
            {
                "key": "summary",
                "title": "Summary",
                "fields": [
                    {"key": "title", "label": "Title", "kind": "text"},
                    {"key": "amount", "label": "Amount", "kind": "currency", "currency": "USD"},
                ],
            }
        ],
    }

    validate_legacy_custom_artifact_content(render_spec, {"title": "Renewal", "amount": 42})
    with pytest.raises(ValueError, match="exactly match"):
        validate_legacy_custom_artifact_content(render_spec, {"title": "Renewal"})


def test_draft_content_contract_rejects_legacy_renderer_shape() -> None:
    content = {
        "render_spec": {
            "version": 1,
            "sections": [
                {
                    "key": "summary",
                    "title": "Summary",
                    "fields": [{"key": "title", "label": "Title", "kind": "text"}],
                }
            ],
        },
        "example_content": {"title": "Renewal"},
    }

    with pytest.raises(ValidationError):
        CustomArtifactDraftContent.model_validate(content)
    with pytest.raises(ValueError):
        normalize_artifact_content("draft_artifact_renderer", content)


def test_draft_summarizer_preserves_legacy_field_count() -> None:
    from framework.artifacts.summarizers import get_summarizer

    summarize = get_summarizer("draft_artifact_renderer")
    summary = summarize(
        {
            "render_spec": {
                "version": 1,
                "sections": [
                    {
                        "key": "summary",
                        "title": "Summary",
                        "fields": [
                            {"key": "title", "label": "Title", "kind": "text"},
                            {"key": "amount", "label": "Amount", "kind": "number"},
                        ],
                    }
                ],
            },
            "example_content": {"title": "Renewal", "amount": 42},
        }
    )

    assert summary["subtitle"] == "2 fields"


def test_shared_enum_binding_uses_the_intersection_of_allowed_values() -> None:
    source = (
        "@surface centered catalog=basic\n@root\n"
        '<Row id="row" align="{{/alignment}}" justify="{{/alignment}}">'
        '<Text id="text">Centered</Text></Row>'
    )
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {"alignment": "center"}}
    )
    assert enum_bound_data_keys(definition.mdx.source) == {"alignment": ("start", "center", "end")}
