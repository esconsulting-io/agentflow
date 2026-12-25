from pydantic import ValidationError
import pytest

from agentflow_core.app.endpoints.agents import AgentUpdateRequest
from agentflow_core.app.endpoints.artifact_types import ArtifactTypeUpdateRequest
from agentflow_core.app.endpoints.mention_types import MentionTypeUpdateRequest
from agentflow_core.app.endpoints.tools import ToolUpdateRequest


@pytest.mark.parametrize(
    "request_model", [AgentUpdateRequest, ToolUpdateRequest, ArtifactTypeUpdateRequest, MentionTypeUpdateRequest]
)
def test_catalog_updates_preserve_exact_icon_ids_and_reject_nonrenderable_selections(request_model):
    asset_id = "6d1d6bbe-7f6a-4aa5-b55c-c566349d4b12"
    assert request_model(icon=asset_id).icon == asset_id
    assert request_model(icon="crew-lead").icon == "crew-lead"
    for invalid in (asset_id.upper(), " crew-lead ", "custom:logo"):
        with pytest.raises(ValidationError, match="supported built-in icon"):
            request_model(icon=invalid)
