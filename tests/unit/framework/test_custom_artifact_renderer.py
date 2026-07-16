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
    return CustomArtifactRenderSpec(
        fields=[
            {"key": "renewal_value", "label": "Renewal value", "kind": "metric"},
            {"key": "health", "label": "Health", "kind": "status"},
            {"key": "risks", "label": "Key risks", "kind": "list"},
            {"key": "next_step", "label": "Recommended next step", "kind": "text"},
        ]
    )


def _example_content() -> dict:
    return {
        "renewal_value": "$240K",
        "health": "At risk",
        "risks": ["Executive sponsor is unconfirmed."],
        "next_step": "Schedule a renewal review.",
    }


def test_custom_artifact_render_spec_rejects_duplicate_field_keys() -> None:
    with pytest.raises(ValidationError, match="field keys must be unique"):
        CustomArtifactRenderSpec(
            fields=[
                {"key": "health", "label": "Health", "kind": "status"},
                {"key": "health", "label": "Account health", "kind": "text"},
            ]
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
        ({"renewal_value": "$240K"}, "missing"),
        ({**_example_content(), "owner": "Nora"}, "unknown"),
        ({**_example_content(), "risks": "Executive sponsor is unconfirmed."}, "list of strings"),
        ({**_example_content(), "health": ""}, "non-empty string"),
    ],
)
def test_custom_artifact_content_rejects_contract_drift(content: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        validate_custom_artifact_content(_render_spec(), content)


def test_custom_artifact_teaching_prompt_uses_exact_json_contract() -> None:
    prompt = build_custom_artifact_teaching_prompt(
        name="renewal_brief",
        label="Renewal brief",
        description="Summarize the renewal position and next step.",
        render_spec=_render_spec(),
        example_content=_example_content(),
    )

    assert "<renewal_brief>" in prompt
    assert '"risks": [' in prompt
    assert "`renewal_value` (string): Renewal value" in prompt
    assert "Do not add, omit, rename, or change the type of any field." in prompt


@pytest.mark.asyncio
async def test_artifact_persistence_rejects_content_that_does_not_match_tenant_render_spec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _get_artifact(_db, _artifact_type: str, *, include_unavailable: bool = False):
        assert include_unavailable is True
        return SimpleNamespace(render_spec=_render_spec().model_dump(mode="json"))

    monkeypatch.setattr(artifact_service, "get_artifact", _get_artifact)
    monkeypatch.setattr(artifact_service, "get_artifact_default", lambda _artifact_type: None)
    artifact_service._is_code_owned_artifact.cache_clear()

    with pytest.raises(ArtifactContentValidationError, match="does not match"):
        await artifact_service._validate_content_for_persistence(
            object(),
            "renewal_brief",
            {**_example_content(), "health": ""},
        )
