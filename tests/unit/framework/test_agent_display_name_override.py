from __future__ import annotations

from pydantic import ValidationError
import pytest

from agentflow_core.app.endpoints import agents


def test_a_blank_override_is_rejected_instead_of_clearing():
    with pytest.raises(ValidationError, match="send null to clear it"):
        agents.AgentUpdateRequest(display_name_override="   ")
