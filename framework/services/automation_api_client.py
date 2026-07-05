"""Thin Syncly API client for workflow-owned automations."""

from __future__ import annotations

from typing import Any

from framework.exceptions import ToolError
from framework.utils.graphql_helper import execute_graphql

CREATE_AUTOMATION_MUTATION = """
mutation CreateAutomation($input: CreateAutomationInput!) {
  createAutomation(input: $input) {
    success
    message
    error
    automation
  }
}
"""

UPDATE_AUTOMATION_MUTATION = """
mutation UpdateAutomation($input: UpdateAutomationInput!) {
  updateAutomation(input: $input) {
    success
    message
    error
    automation
  }
}
"""

LAUNCH_AUTOMATION_MUTATION = """
mutation LaunchAutomation($journeyUuid: ID!) {
  launchAutomation(journeyUuid: $journeyUuid) {
    success
    message
    error
    automation
  }
}
"""

PAUSE_AUTOMATION_MUTATION = """
mutation PauseAutomation($journeyUuid: ID!) {
  pauseAutomation(journeyUuid: $journeyUuid) {
    success
    message
    error
    automation
  }
}
"""

RESUME_AUTOMATION_MUTATION = """
mutation ResumeAutomation($journeyUuid: ID!) {
  resumeAutomation(journeyUuid: $journeyUuid) {
    success
    message
    error
    automation
  }
}
"""

DELETE_AUTOMATION_MUTATION = """
mutation DeleteAutomation($journeyUuid: ID!) {
  deleteAutomation(journeyUuid: $journeyUuid) {
    success
    message
    error
    automation
  }
}
"""

RUN_AUTOMATION_NOW_MUTATION = """
mutation RunAutomationNow($journeyUuid: ID!, $triggerKey: String) {
  runAutomationNow(journeyUuid: $journeyUuid, triggerKey: $triggerKey) {
    success
    message
    error
    automation
  }
}
"""

LIST_AUTOMATION_JOURNEYS_QUERY = """
query ListAutomationJourneys {
  journeys {
    uuid
    name
    objectType
    workflowType
    status
    activeVersion
    metadata
    lastRunAt
    createdAt
    updatedAt
  }
}
"""

GET_AUTOMATION_JOURNEY_QUERY = """
query GetAutomationJourney($uuid: ID!) {
  journey(uuid: $uuid) {
    uuid
    name
    objectType
    workflowType
    status
    activeVersion
    metadata
    lastRunAt
    createdAt
    updatedAt
    nodes {
      uuid
      key
      type
      nodeType
      name
      description
      icon
      config
      buildStatus
      buildError
      externalResourceId
      createdAt
      updatedAt
    }
    edges {
      uuid
      fromNodeId
      toNodeId
      condition
      createdAt
    }
  }
}
"""

LIST_AUTOMATION_ENTRY_TRIGGERS_QUERY = """
query ListAutomationEntryTriggers($journeyUuid: ID!) {
  entryTriggers(journeyUuid: $journeyUuid) {
    uuid
    key
    name
    type
    active
    triggerConfig
    deduplication
    rateLimit
    priority
    schedule
    timezone
    lastExecutedAt
    nextExecutionAt
    createdAt
    updatedAt
  }
}
"""


async def list_automation_journeys_via_api(*, tool_name: str) -> list[dict[str, Any]]:
    result = await execute_graphql(
        "ListAutomationJourneys",
        LIST_AUTOMATION_JOURNEYS_QUERY,
        {},
        tool_name=tool_name,
    )
    return _required_list_result(result, "journeys", tool_name=tool_name)


async def get_automation_journey_via_api(journey_uuid: str, *, tool_name: str) -> dict[str, Any] | None:
    result = await execute_graphql(
        "GetAutomationJourney",
        GET_AUTOMATION_JOURNEY_QUERY,
        {"uuid": journey_uuid},
        tool_name=tool_name,
    )
    return _optional_object_result(result, "journey", tool_name=tool_name)


async def list_automation_entry_triggers_via_api(journey_uuid: str, *, tool_name: str) -> list[dict[str, Any]]:
    result = await execute_graphql(
        "ListAutomationEntryTriggers",
        LIST_AUTOMATION_ENTRY_TRIGGERS_QUERY,
        {"journeyUuid": journey_uuid},
        tool_name=tool_name,
    )
    return _required_list_result(result, "entryTriggers", tool_name=tool_name)


async def create_automation_via_api(input_payload: dict[str, Any], *, tool_name: str) -> dict[str, Any]:
    result = await execute_graphql(
        "CreateAutomation",
        CREATE_AUTOMATION_MUTATION,
        {"input": input_payload},
        tool_name=tool_name,
    )
    return _required_mutation_result(result, "createAutomation", tool_name=tool_name)


async def update_automation_via_api(input_payload: dict[str, Any], *, tool_name: str) -> dict[str, Any]:
    result = await execute_graphql(
        "UpdateAutomation",
        UPDATE_AUTOMATION_MUTATION,
        {"input": input_payload},
        tool_name=tool_name,
    )
    return _required_mutation_result(result, "updateAutomation", tool_name=tool_name)


async def launch_automation_via_api(journey_uuid: str, *, tool_name: str) -> dict[str, Any]:
    result = await execute_graphql(
        "LaunchAutomation",
        LAUNCH_AUTOMATION_MUTATION,
        {"journeyUuid": journey_uuid},
        tool_name=tool_name,
    )
    return _required_mutation_result(result, "launchAutomation", tool_name=tool_name)


async def pause_automation_via_api(journey_uuid: str, *, tool_name: str) -> dict[str, Any]:
    result = await execute_graphql(
        "PauseAutomation",
        PAUSE_AUTOMATION_MUTATION,
        {"journeyUuid": journey_uuid},
        tool_name=tool_name,
    )
    return _required_mutation_result(result, "pauseAutomation", tool_name=tool_name)


async def resume_automation_via_api(journey_uuid: str, *, tool_name: str) -> dict[str, Any]:
    result = await execute_graphql(
        "ResumeAutomation",
        RESUME_AUTOMATION_MUTATION,
        {"journeyUuid": journey_uuid},
        tool_name=tool_name,
    )
    return _required_mutation_result(result, "resumeAutomation", tool_name=tool_name)


async def delete_automation_via_api(journey_uuid: str, *, tool_name: str) -> dict[str, Any]:
    result = await execute_graphql(
        "DeleteAutomation",
        DELETE_AUTOMATION_MUTATION,
        {"journeyUuid": journey_uuid},
        tool_name=tool_name,
    )
    return _required_mutation_result(result, "deleteAutomation", tool_name=tool_name)


async def run_automation_now_via_api(
    journey_uuid: str,
    *,
    trigger_key: str | None = None,
    tool_name: str,
) -> dict[str, Any]:
    result = await execute_graphql(
        "RunAutomationNow",
        RUN_AUTOMATION_NOW_MUTATION,
        {"journeyUuid": journey_uuid, "triggerKey": trigger_key},
        tool_name=tool_name,
    )
    return _required_mutation_result(result, "runAutomationNow", tool_name=tool_name)


def _required_list_result(response: dict[str, Any], key: str, *, tool_name: str) -> list[dict[str, Any]]:
    payload = response.get(key) if isinstance(response, dict) else None
    if not isinstance(payload, list):
        raise ToolError(f"Automation API response missing `{key}`", tool_name=tool_name)
    if not all(isinstance(item, dict) for item in payload):
        raise ToolError(f"Automation API response `{key}` contained an invalid row", tool_name=tool_name)
    return payload


def _optional_object_result(response: dict[str, Any], key: str, *, tool_name: str) -> dict[str, Any] | None:
    payload = response.get(key) if isinstance(response, dict) else None
    if payload is None:
        return None
    if not isinstance(payload, dict):
        raise ToolError(f"Automation API response `{key}` contained an invalid object", tool_name=tool_name)
    return payload


def _required_mutation_result(response: dict[str, Any], key: str, *, tool_name: str) -> dict[str, Any]:
    payload = response.get(key) if isinstance(response, dict) else None
    if not isinstance(payload, dict):
        raise ToolError(f"Automation API response missing `{key}`", tool_name=tool_name)
    if payload.get("success") is not True:
        error = payload.get("error") if isinstance(payload.get("error"), str) else "Automation API request failed"
        raise ToolError(error, tool_name=tool_name)
    automation = payload.get("automation")
    if not isinstance(automation, dict):
        raise ToolError("Automation API response missing automation snapshot", tool_name=tool_name)
    return payload
