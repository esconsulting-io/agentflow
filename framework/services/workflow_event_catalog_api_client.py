"""Thin client for the API-owned workflow event catalog."""

from __future__ import annotations

from typing import Any

from framework.utils.graphql_helper import execute_graphql

WORKFLOW_EVENT_CATALOG_QUERY = """
query WorkflowEventCatalog {
  journeyEventCatalog {
    sources {
      id
      label
      events {
        source
        eventType
        label
        description
        supportedSurfaces
        objectTypes
        waitFilterFields
        defaultWaitFilter
      }
    }
  }
}
"""


async def fetch_workflow_event_catalog_via_api(*, tool_name: str) -> dict[str, Any]:
    return await execute_graphql(
        "WorkflowEventCatalog",
        WORKFLOW_EVENT_CATALOG_QUERY,
        tool_name=tool_name,
        prefer_internal_auth=True,
    )
