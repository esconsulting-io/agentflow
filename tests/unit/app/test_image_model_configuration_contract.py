"""Agents cannot own an image-provider choice; the image tool uses tenant settings."""

from pydantic import ValidationError
import pytest

from agentflow_core.app.endpoints.agents import AgentCreateRequest, AgentUpdateRequest


@pytest.mark.parametrize(
    ("model", "body"),
    [
        (AgentUpdateRequest, {}),
        (AgentCreateRequest, {"name": "Pic", "description": "Generate images"}),
    ],
)
def test_agent_mutations_reject_image_model_override(model, body):
    model.model_validate(body)
    with pytest.raises(ValidationError) as error:
        model.model_validate({**body, "image_generation_model": "openai/gpt-image-2.6-flare"})
    assert [(item["loc"], item["type"]) for item in error.value.errors()] == [
        (("image_generation_model",), "extra_forbidden")
    ]
