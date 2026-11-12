from __future__ import annotations

import pytest

from app.endpoints.integrations import _runtime_availability_response
from framework.integrations.availability import IntegrationAvailability

pytestmark = pytest.mark.unit


def test_runtime_availability_response_preserves_shared_source() -> None:
    response = _runtime_availability_response(
        IntegrationAvailability(
            integration_id="slack_agent",
            configured=True,
            source="shared",
            status="configured",
            reason="Slack is available through contoso.",
        )
    )

    assert response.configured is True
    assert response.state == "available"
    assert response.source == "shared"
    assert response.message == "Slack is available through contoso."
