from __future__ import annotations

from types import SimpleNamespace

from pydantic import ValidationError
import pytest

from framework.artifacts.custom_renderer import (
    CustomArtifactDefinition,
    CustomArtifactRenderSpec,
    build_custom_artifact_teaching_prompt,
    validate_custom_artifact_content,
)
from framework.artifacts.specs import ArtifactContentValidationError
from framework.services import artifact_service

pytestmark = pytest.mark.unit


def _render_spec() -> CustomArtifactRenderSpec:
    return CustomArtifactRenderSpec.model_validate(
        {
            "version": 1,
            "sections": [
                {
                    "key": "overview",
                    "title": "Overview",
                    "fields": [
                        {
                            "key": "renewal_value",
                            "label": "Renewal value",
                            "kind": "currency",
                            "currency": "USD",
                            "decimal_places": 0,
                        },
                        {
                            "key": "health",
                            "label": "Health",
                            "kind": "status",
                            "options": [
                                {"value": "healthy", "label": "Healthy", "tone": "positive"},
                                {"value": "at_risk", "label": "At risk", "tone": "warning"},
                            ],
                        },
                        {"key": "renewal_date", "label": "Renewal date", "kind": "date"},
                    ],
                },
                {
                    "key": "recommendation",
                    "title": "Recommendation",
                    "description": "Choose the follow-up that should happen next.",
                    "fields": [
                        {"key": "risks", "label": "Key risks", "kind": "list"},
                        {"key": "next_step", "label": "Recommended next step", "kind": "text"},
                        {
                            "key": "priority",
                            "label": "Renewal priority",
                            "kind": "select",
                            "helper_text": "Choose the priority that best reflects the follow-up urgency.",
                            "required": False,
                            "options": [
                                {"value": "high", "label": "High priority"},
                                {"value": "medium", "label": "Medium priority"},
                                {"value": "low", "label": "Low priority"},
                            ],
                        },
                    ],
                },
            ],
        }
    )


def _example_content() -> dict:
    return {
        "renewal_value": 240000,
        "health": "at_risk",
        "renewal_date": "2026-10-15",
        "risks": ["Executive sponsor is unconfirmed."],
        "next_step": "Schedule a renewal review.",
        "priority": "high",
    }


def test_custom_artifact_render_spec_rejects_duplicate_field_keys_across_sections() -> None:
    with pytest.raises(ValidationError, match="field keys must be unique"):
        CustomArtifactRenderSpec.model_validate(
            {
                "version": 1,
                "sections": [
                    {
                        "key": "summary",
                        "title": "Summary",
                        "fields": [{"key": "health", "label": "Health", "kind": "text"}],
                    },
                    {
                        "key": "details",
                        "title": "Details",
                        "fields": [{"key": "health", "label": "Account health", "kind": "text"}],
                    },
                ],
            }
        )


def test_custom_artifact_render_spec_requires_explicit_version() -> None:
    with pytest.raises(ValidationError, match="version"):
        CustomArtifactRenderSpec.model_validate(
            {
                "sections": [
                    {
                        "key": "summary",
                        "title": "Summary",
                        "fields": [{"key": "health", "label": "Health", "kind": "text"}],
                    }
                ]
            }
        )


def test_custom_artifact_render_spec_rejects_unknown_currency() -> None:
    with pytest.raises(ValidationError, match="ISO 4217"):
        CustomArtifactRenderSpec.model_validate(
            {
                "version": 1,
                "sections": [
                    {
                        "key": "overview",
                        "title": "Overview",
                        "fields": [
                            {
                                "key": "value",
                                "label": "Value",
                                "kind": "currency",
                                "currency": "ZZZ",
                            }
                        ],
                    }
                ],
            }
        )


def test_custom_artifact_render_spec_rejects_duplicate_option_values() -> None:
    with pytest.raises(ValidationError, match="option values must be unique"):
        CustomArtifactRenderSpec.model_validate(
            {
                "version": 1,
                "sections": [
                    {
                        "key": "decision",
                        "title": "Decision",
                        "fields": [
                            {
                                "key": "priority",
                                "label": "Priority",
                                "kind": "select",
                                "options": [
                                    {"value": "high", "label": "High"},
                                    {"value": "high", "label": "Urgent"},
                                ],
                            }
                        ],
                    }
                ],
            }
        )


def test_custom_artifact_definition_rejects_catalog_metadata() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        CustomArtifactDefinition.model_validate(
            {
                "label": "Renewal brief",
                "render_spec": _render_spec(),
                "example_content": _example_content(),
            }
        )


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ({"renewal_value": 240000}, "missing"),
        ({**_example_content(), "owner": "Nora"}, "unknown"),
        ({**_example_content(), "risks": "Executive sponsor is unconfirmed."}, "list of strings"),
        ({**_example_content(), "renewal_value": "$240K"}, "finite number"),
        ({**_example_content(), "health": "unknown"}, "declared option"),
        ({**_example_content(), "renewal_date": "October 15"}, "YYYY-MM-DD"),
        ({**_example_content(), "priority": "urgent"}, "declared option"),
    ],
)
def test_custom_artifact_content_rejects_contract_drift(content: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        validate_custom_artifact_content(_render_spec(), content)


def test_optional_select_accepts_explicit_null() -> None:
    validate_custom_artifact_content(_render_spec(), {**_example_content(), "priority": None})


def test_custom_artifact_teaching_prompt_uses_exact_semantic_contract() -> None:
    prompt = build_custom_artifact_teaching_prompt(
        name="renewal_brief",
        label="Renewal brief",
        description="Summarize the renewal position and next step.",
        render_spec=_render_spec(),
        example_content=_example_content(),
    )

    assert "<renewal_brief>" in prompt
    assert '"risks": [' in prompt
    assert "`renewal_value` (number rendered as USD currency): Renewal value" in prompt
    assert "`health` (string; one of `healthy`, `at_risk`): Health" in prompt
    assert "`priority` (string or null; one of `high`, `medium`, `low`): Renewal priority" in prompt
    assert "Do not add, omit, rename, or change the type of any field." in prompt


@pytest.mark.asyncio
async def test_artifact_persistence_rejects_content_that_does_not_match_tenant_render_spec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _get_artifact(
        _db,
        _artifact_type: str,
        *,
        include_unavailable: bool = False,
        include_deleted_renderer: bool = False,
    ):
        assert include_unavailable is True
        assert include_deleted_renderer is True
        return SimpleNamespace(render_spec=_render_spec().model_dump(mode="json"))

    monkeypatch.setattr(artifact_service, "get_artifact", _get_artifact)
    monkeypatch.setattr(artifact_service, "get_artifact_default", lambda _artifact_type: None)

    with pytest.raises(ArtifactContentValidationError, match="does not match"):
        await artifact_service._validate_content_for_persistence(
            object(),
            "renewal_brief",
            {**_example_content(), "priority": "urgent"},
        )
