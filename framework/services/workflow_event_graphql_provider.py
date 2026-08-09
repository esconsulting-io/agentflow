"""Current GraphQL implementation of the workflow-event provider contract."""

from __future__ import annotations

from framework.exceptions import ToolError
from framework.extensions.workflow_events import (
    WorkflowEventWaitCancellation,
    WorkflowEventWaitHandle,
    WorkflowEventWaitRequest,
    workflow_event_provider_registry,
)
from framework.utils.graphql_helper import execute_graphql
from framework.utils.validation import validate_exact_string

_TOOL_NAME = "goal_runtime_primitive"
_ACCEPTED_DUPLICATE_REASON = "duplicate_entry"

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

REQUEST_GOAL_WORKFLOW_PRIMITIVE_MUTATION = """
mutation RequestAgentflowGoalWorkflowPrimitive($input: RequestAgentflowGoalWorkflowPrimitiveInput!) {
  requestAgentflowGoalWorkflowPrimitive(input: $input) {
    entered
    reason
    instanceUuid
    journeyUuid
  }
}
"""

CANCEL_JOURNEY_INSTANCE_MUTATION = """
mutation CancelJourneyInstance($id: ID!, $reason: String) {
  cancelJourneyInstance(id: $id, reason: $reason) {
    uuid
    state
  }
}
"""


class GraphQLWorkflowEventProvider:
    """Syncly GraphQL transport retained as the built-in provider during extraction."""

    async def fetch_event_catalog(self, *, tool_name: str) -> dict[str, object]:
        return await execute_graphql(
            "WorkflowEventCatalog",
            WORKFLOW_EVENT_CATALOG_QUERY,
            tool_name=tool_name,
            prefer_internal_auth=True,
        )

    async def start_external_wait(self, request: WorkflowEventWaitRequest) -> WorkflowEventWaitHandle:
        result = await execute_graphql(
            "RequestAgentflowGoalWorkflowPrimitive",
            REQUEST_GOAL_WORKFLOW_PRIMITIVE_MUTATION,
            {
                "input": {
                    "primitive": request.primitive,
                    "continuationId": request.continuation_id,
                    "idempotencyKey": request.idempotency_key,
                    "userId": request.user_id,
                    "summary": request.summary,
                    "config": request.config,
                    "metadata": request.metadata,
                }
            },
            tool_name=_TOOL_NAME,
            prefer_internal_auth=True,
        )
        payload = result.get("requestAgentflowGoalWorkflowPrimitive") if isinstance(result, dict) else None
        if not isinstance(payload, dict):
            raise ToolError("Goal workflow primitive response missing result", tool_name=_TOOL_NAME)
        if payload.get("entered") is not True and payload.get("reason") != _ACCEPTED_DUPLICATE_REASON:
            reason = payload.get("reason")
            raise ToolError(
                f"Goal workflow primitive entry failed: {reason or 'unknown reason'}",
                tool_name=_TOOL_NAME,
                is_retryable=True,
                error_type="GOAL_WORKFLOW_PRIMITIVE_ENTRY_FAILED",
            )
        return WorkflowEventWaitHandle(
            workflow_run_id=validate_exact_string(
                payload.get("instanceUuid"),
                field_name="requestAgentflowGoalWorkflowPrimitive.instanceUuid",
                tool_name=_TOOL_NAME,
                max_length=255,
            ),
            workflow_id=validate_exact_string(
                payload.get("journeyUuid"),
                field_name="requestAgentflowGoalWorkflowPrimitive.journeyUuid",
                tool_name=_TOOL_NAME,
                max_length=255,
            ),
        )

    async def cancel_external_wait(self, request: WorkflowEventWaitCancellation) -> None:
        result = await execute_graphql(
            "CancelJourneyInstance",
            CANCEL_JOURNEY_INSTANCE_MUTATION,
            {"id": request.workflow_run_id, "reason": request.reason},
            tool_name=_TOOL_NAME,
            prefer_internal_auth=True,
        )
        payload = result.get("cancelJourneyInstance") if isinstance(result, dict) else None
        if not isinstance(payload, dict):
            raise ToolError("Goal workflow cancellation response missing journey instance", tool_name=_TOOL_NAME)


graphql_workflow_event_provider = GraphQLWorkflowEventProvider()


def register_default_workflow_event_provider() -> None:
    """Register the current built-in transport once during startup composition."""
    workflow_event_provider_registry.register_default(graphql_workflow_event_provider)


__all__ = [
    "GraphQLWorkflowEventProvider",
    "graphql_workflow_event_provider",
    "register_default_workflow_event_provider",
]
