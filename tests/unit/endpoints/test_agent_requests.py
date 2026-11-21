"""Request contracts of ``POST /agents`` and ``PATCH /agents/{agent_id}``."""

import uuid

from pydantic import ValidationError
import pytest

from app.endpoints.agents import AgentCreateRequest, AgentUpdateRequest
from app.endpoints.shared import AgentPromptPreviewDefinition

_NAME = {"name": "Research helper", "description": "Researches an account"}
_CREATED_BLOCK = {
    "action": "create",
    "block_id": "custom_block",
    "block_type": "static",
    "body": "Custom body",
    "description": "Custom",
    "message": "system",
    "mode": "cached",
    "scope": "conversation",
    "tags": [],
}
_TEMPLATED_LISTS = (
    "tool_ids",
    "skill_ids",
    "artifact_type_ids",
    "knowledge_base_ids",
    "prompt_block_ids",
    "mention_type_ids",
    "parent_ids",
)


def test_create_omits_every_list_for_the_template() -> None:
    request = AgentCreateRequest(**_NAME)

    assert all(getattr(request, field) is None for field in _TEMPLATED_LISTS)
    # Guardrails have no template: an omitted list means the new agent holds none.
    assert request.guardrail_ids == []
    assert set(AgentCreateRequest.model_json_schema()["required"]) == {"name", "description"}


def test_create_keeps_explicit_empty_lists() -> None:
    request = AgentCreateRequest(**_NAME, **dict.fromkeys(_TEMPLATED_LISTS, []))

    assert all(getattr(request, field) == [] for field in _TEMPLATED_LISTS)


@pytest.mark.parametrize("field", _TEMPLATED_LISTS)
def test_create_rejects_null_lists(field: str) -> None:
    with pytest.raises(ValidationError, match=field):
        AgentCreateRequest(**_NAME, **{field: None})


@pytest.mark.parametrize("field", ["kb_ids", "artifact_ids", "block_ids", "enabled", "system_prompt"])
def test_create_rejects_retired_fields(field: str) -> None:
    with pytest.raises(ValidationError, match=field):
        AgentCreateRequest(**_NAME, **{field: []})


@pytest.mark.parametrize("field", [*_TEMPLATED_LISTS, "tool_approval_overrides", "mention_type_keys"])
def test_update_rejects_assignment_lists(field: str) -> None:
    with pytest.raises(ValidationError, match=field):
        AgentUpdateRequest(**{field: []})


@pytest.mark.parametrize(
    ("model", "kwargs"),
    [(AgentCreateRequest, {**_NAME, "name": " Research"}), (AgentUpdateRequest, {"name": "Research "})],
)
def test_mutations_reject_noncanonical_names(model, kwargs) -> None:
    with pytest.raises(ValidationError, match="leading or trailing whitespace"):
        model(**kwargs)


def test_mutations_reject_top_p_without_declared_support() -> None:
    with pytest.raises(ValidationError, match="does not support Top P overrides"):
        AgentCreateRequest(**_NAME, llm_config={"model": "openai/gpt-5.5", "top_p": 0.8})
    with pytest.raises(ValidationError, match="does not support Top P overrides"):
        AgentUpdateRequest(llm_config={"model": "openai/gpt-5.5", "top_p": 0.8})


def test_create_accepts_create_only_prompt_composition() -> None:
    request = AgentCreateRequest(
        **_NAME, prompt_block_ids=["communication", "custom_block"], block_mutations=[_CREATED_BLOCK]
    )

    assert request.prompt_block_ids == ["communication", "custom_block"]
    assert request.block_mutations is not None and request.block_mutations[0].action == "create"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"block_mutations": [_CREATED_BLOCK]}, "require prompt_block_ids"),
        ({"prompt_block_ids": ["communication"], "block_mutations": [_CREATED_BLOCK]}, "must be selected"),
        ({"prompt_block_ids": ["custom_block"], "block_mutations": [_CREATED_BLOCK, _CREATED_BLOCK]}, "duplicate"),
    ],
)
def test_create_rejects_inconsistent_prompt_composition(kwargs, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        AgentCreateRequest(**_NAME, **kwargs)


def test_create_rejects_update_prompt_mutation() -> None:
    with pytest.raises(ValidationError):
        AgentCreateRequest(
            **_NAME,
            prompt_block_ids=["communication"],
            block_mutations=[{"action": "update", "block_id": "communication", "expected_revision": 1, "body": "x"}],
        )


@pytest.mark.parametrize(("model", "kwargs"), [(AgentCreateRequest, _NAME), (AgentUpdateRequest, {})])
def test_mutations_reject_coerced_flags(model, kwargs) -> None:
    with pytest.raises(ValidationError, match="enable_reflection"):
        model(**kwargs, enable_reflection="true")


def test_update_rejects_coerced_availability() -> None:
    with pytest.raises(ValidationError, match="available"):
        AgentUpdateRequest(available="false")


def test_create_rejects_duplicate_and_noncanonical_ids() -> None:
    resource_id = str(uuid.uuid4())
    with pytest.raises(ValidationError, match="duplicate"):
        AgentCreateRequest(**_NAME, knowledge_base_ids=[resource_id, resource_id])
    with pytest.raises(ValidationError, match="canonical UUIDs"):
        AgentCreateRequest(**_NAME, skill_ids=["123E4567-E89B-12D3-A456-426614174000"])
    with pytest.raises(ValidationError, match="duplicate"):
        AgentCreateRequest(**_NAME, parent_ids=["a", "a"])


@pytest.mark.parametrize(
    "field",
    ["available", "name", "label", "description", "llm_config", "icon", "enable_reflection", "require_approval"],
)
def test_update_rejects_ambiguous_nulls(field: str) -> None:
    with pytest.raises(ValidationError, match="cannot be null"):
        AgentUpdateRequest(**{field: None})


def test_update_writes_only_the_sent_fields_and_clears_empty_criteria() -> None:
    assert AgentUpdateRequest().updates() == {}
    assert AgentUpdateRequest(reflection_model=None).updates() == {"reflection_model": None}
    assert AgentUpdateRequest(reflection_criteria="").updates() == {"reflection_criteria": None}
    assert AgentUpdateRequest(available=False).updates() == {"available": False}


@pytest.mark.parametrize(
    "model, settings",
    [
        (AgentCreateRequest, _NAME),
        (AgentPromptPreviewDefinition, {**_NAME, "voice": "default", "style": "default", "verbosity": "medium"}),
    ],
)
def test_agent_authoring_preserves_a_large_assigned_artifact_catalog(model, settings) -> None:
    """A 62-artifact system agent must preview or clone without dropping assignments."""
    artifact_ids = [str(uuid.UUID(int=index + 1)) for index in range(62)]
    request = model(**settings, artifact_type_ids=artifact_ids)
    assert request.artifact_type_ids == artifact_ids

    oversized = [str(uuid.UUID(int=index + 1)) for index in range(1001)]
    with pytest.raises(ValidationError, match="artifact_type_ids.*cannot contain more than 1000 entries"):
        model(**settings, artifact_type_ids=oversized)
