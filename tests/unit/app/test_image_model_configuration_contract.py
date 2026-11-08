"""Agents cannot own an image-provider choice; the image tool uses tenant settings."""

from pydantic import ValidationError
import pytest

from app.endpoints.shared import AgentConfigUpdate
from app.endpoints.subagents import SubAgentCreateRequest, SubAgentUpdateRequest


@pytest.mark.parametrize(
    ("model", "body"),
    [
        (AgentConfigUpdate, {}),
        (SubAgentUpdateRequest, {}),
        (
            SubAgentCreateRequest,
            {
                "name": "Pic",
                "description": "Generate images",
                "tool_ids": [],
                "kb_ids": [],
                "skill_ids": [],
                "artifact_ids": [],
                "guardrail_ids": [],
            },
        ),
    ],
)
def test_agent_mutations_reject_image_model_override(model, body):
    model.model_validate(body)
    with pytest.raises(ValidationError) as error:
        model.model_validate({**body, "image_generation_model": "openai/gpt-image-1.5"})
    assert [(item["loc"], item["type"]) for item in error.value.errors()] == [
        (("image_generation_model",), "extra_forbidden")
    ]
