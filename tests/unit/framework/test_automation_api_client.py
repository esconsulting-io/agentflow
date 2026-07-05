from __future__ import annotations

import pytest

from framework.exceptions import ToolError
from framework.services.automation_api_client import (
    _optional_object_result,
    _required_list_result,
    _required_mutation_result,
)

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


def test_required_list_result_returns_rows():
    rows = [{"uuid": "journey-1"}]

    assert _required_list_result({"journeys": rows}, "journeys", tool_name="list_automations") is rows


@pytest.mark.parametrize("response", [{}, {"journeys": None}, {"journeys": {}}])
def test_required_list_result_rejects_missing_or_invalid_list(response):
    with pytest.raises(ToolError, match="Automation API response missing `journeys`"):
        _required_list_result(response, "journeys", tool_name="list_automations")


def test_required_list_result_rejects_invalid_row():
    with pytest.raises(ToolError, match="contained an invalid row"):
        _required_list_result({"journeys": ["journey-1"]}, "journeys", tool_name="list_automations")


def test_optional_object_result_returns_object_or_none():
    row = {"uuid": "journey-1"}

    assert _optional_object_result({"journey": row}, "journey", tool_name="get_automation") is row
    assert _optional_object_result({"journey": None}, "journey", tool_name="get_automation") is None


def test_optional_object_result_rejects_invalid_object():
    with pytest.raises(ToolError, match="contained an invalid object"):
        _optional_object_result({"journey": []}, "journey", tool_name="get_automation")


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
