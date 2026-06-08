from __future__ import annotations

import pytest

from framework.exceptions import ToolError
from framework.services.automation_api_client import _required_mutation_result

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def test_required_mutation_result_returns_success_payload():
    payload = {
        "success": True,
        "message": "Created",
        "automation": {"journeyUuid": "journey-123"},
    }

    assert (
        _required_mutation_result(
            {"createAutomation": payload},
            "createAutomation",
            tool_name="create_automation",
        )
        is payload
    )


@pytest.mark.parametrize("response", [{}, {"createAutomation": None}, {"createAutomation": "ok"}])
def test_required_mutation_result_rejects_missing_or_invalid_payload(response):
    with pytest.raises(ToolError, match="Automation API response missing `createAutomation`"):
        _required_mutation_result(response, "createAutomation", tool_name="create_automation")


def test_required_mutation_result_rejects_non_dict_response():
    with pytest.raises(ToolError, match="Automation API response missing `createAutomation`"):
        _required_mutation_result([], "createAutomation", tool_name="create_automation")  # type: ignore[arg-type]


def test_required_mutation_result_rejects_failed_response_with_backend_error():
    with pytest.raises(ToolError, match="Backend said no"):
        _required_mutation_result(
            {"createAutomation": {"success": False, "error": "Backend said no", "automation": {}}},
            "createAutomation",
            tool_name="create_automation",
        )


def test_required_mutation_result_rejects_failed_response_without_backend_error():
    with pytest.raises(ToolError, match="Automation API request failed"):
        _required_mutation_result(
            {"createAutomation": {"success": False, "automation": {}}},
            "createAutomation",
            tool_name="create_automation",
        )


@pytest.mark.parametrize("automation", [None, [], "journey-123"])
def test_required_mutation_result_rejects_missing_automation_snapshot(automation):
    with pytest.raises(ToolError, match="Automation API response missing automation snapshot"):
        _required_mutation_result(
            {"createAutomation": {"success": True, "automation": automation}},
            "createAutomation",
            tool_name="create_automation",
        )
