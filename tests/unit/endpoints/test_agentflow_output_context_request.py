from __future__ import annotations

from pydantic import ValidationError
import pytest

from agentflow_core.app.endpoints.shared import BaseAgentRequest


def test_bare_agentflow_artifact_id_is_rejected_at_the_request_boundary() -> None:
    with pytest.raises(ValidationError, match="'<conversation_id>::<artifact_id>'"):
        BaseAgentRequest(
            message="Use the prior step",
            context_refs=[{"ref_system": "agentflow", "ref_type": "agentflow_artifact", "ref_id": "art_bare"}],
        )
