"""
Reminder Tools

GraphQL-based tools for managing user reminders via the Syncly API.
"""

import logging
from typing import Any, Literal

from framework.base_client import depends_on_client
from framework.exceptions import ToolError
from framework.utils.graphql_helper import execute_graphql

logger = logging.getLogger(__name__)

# Type aliases
ReminderStatus = Literal["pending", "sent", "cancelled"]
ReminderDeliveryMethod = Literal["in_app", "slack", "email"]

# ---------- GraphQL Documents ----------

LIST_REMINDERS_QUERY = """
query Reminders($status: ReminderStatus) {
  reminders(status: $status) {
    uuid
    title
    body
    scheduledAt
    deliveryMethod
    status
    sentAt
    meetingUuid: meeting { uuid name }
    taskUuid: task { uuid name }
    recordId
    createdAt
  }
}
"""

GET_REMINDER_QUERY = """
query Reminder($uuid: ID!) {
  reminder(uuid: $uuid) {
    uuid
    title
    body
    scheduledAt
    deliveryMethod
    deliveryMetadata
    status
    sentAt
    meeting { uuid name startDateTime }
    task { uuid name }
    recordId
    createdAt
    updatedAt
  }
}
"""

CREATE_REMINDER_MUTATION = """
mutation CreateReminder($input: CreateReminderInput!) {
  createReminder(input: $input) {
    uuid
    title
    body
    scheduledAt
    deliveryMethod
    status
    createdAt
  }
}
"""

CANCEL_REMINDER_MUTATION = """
mutation CancelReminder($uuid: ID!) {
  cancelReminder(uuid: $uuid) {
    uuid
    title
    status
  }
}
"""


# ---------- Tools ----------


@depends_on_client("graphql")
# @tool(
#     name="list_reminders",
#     label="List Reminders",
#     description="List user's reminders, optionally filtered by status (pending, sent, cancelled).",
#     tags=["reminders", "list", "graphql"],
#     group="Reminders",
#     icon="bell",
#     icon_type="heroicon",
#     source_type="reminders",
# )
async def list_reminders(
    status: ReminderStatus | None = None,
) -> list[dict[str, Any]]:
    """
    List user's reminders.

    Args:
        status: Optional filter by status (pending, sent, cancelled)

    Returns:
        list[dict]: List of reminders with uuid, title, scheduledAt, status, etc.
    """
    variables: dict[str, Any] = {}
    if status:
        variables["status"] = status

    try:
        data = await execute_graphql(
            "Reminders",
            LIST_REMINDERS_QUERY,
            variables if variables else None,
            tool_name="list_reminders",
        )
        reminders = data.get("reminders", [])
        return reminders
    except Exception as e:
        logger.error(f"Failed to list reminders: {e}")
        raise ToolError(
            f"Failed to list reminders: {str(e)}",
            tool_name="list_reminders",
        ) from e


@depends_on_client("graphql")
# @tool(
#     name="get_reminder",
#     label="Get Reminder",
#     description="Get details of a specific reminder by UUID.",
#     tags=["reminders", "get", "graphql"],
#     group="Reminders",
#     icon="bell",
#     icon_type="heroicon",
#     source_type="reminders",
# )
async def get_reminder(uuid: str) -> dict[str, Any]:
    """
    Get details of a specific reminder.

    Args:
        uuid: Reminder UUID (from list_reminders or create_reminder).

    Returns:
        dict: Reminder details including title, scheduledAt, status, linked meeting/task
    """
    if not uuid or not uuid.strip():
        raise ToolError("uuid is required", tool_name="get_reminder")

    try:
        data = await execute_graphql(
            "Reminder",
            GET_REMINDER_QUERY,
            {"uuid": uuid.strip()},
            tool_name="get_reminder",
        )
        reminder = data.get("reminder")
        if not reminder:
            raise ToolError(f"Reminder not found: {uuid}", tool_name="get_reminder")
        return reminder
    except ToolError:
        raise
    except Exception as e:
        logger.error(f"Failed to get reminder: {e}")
        raise ToolError(
            f"Failed to get reminder: {str(e)}",
            tool_name="get_reminder",
        ) from e


@depends_on_client("graphql")
# @tool(
#     name="create_reminder",
#     label="Create Reminder",
#     description=(
#         "Create a reminder for the user. Specify title, scheduled time, "
#         "and optionally link to a meeting or task."
#     ),
#     tags=["reminders", "create", "graphql"],
#     group="Reminders",
#     icon="bell_alert",
#     icon_type="heroicon",
#     source_type="reminders",
# )
async def create_reminder(
    title: str,
    scheduled_at: str,
    body: str | None = None,
    delivery_method: ReminderDeliveryMethod = "in_app",
    meeting_uuid: str | None = None,
    task_uuid: str | None = None,
    record_id: str | None = None,
) -> dict[str, Any]:
    """
    Create a reminder for the user.

    Args:
        title: Reminder title (required)
        scheduled_at: When to remind (ISO 8601 datetime, e.g. 2026-02-13T14:00:00Z or 2026-02-13T14:00:00-05:00).
        body: Optional longer description
        delivery_method: How to deliver (in_app, slack, email). Default: in_app
        meeting_uuid: Optional related meeting UUID (from search_meetings).
        task_uuid: Optional related task UUID (from tasks tool results).
        record_id: Optional CRM integration record ID/UUID.

    Returns:
        dict: Created reminder with uuid, title, scheduledAt, status
    """
    if not title or not title.strip():
        raise ToolError("title is required", tool_name="create_reminder")

    if not scheduled_at or not scheduled_at.strip():
        raise ToolError("scheduled_at is required", tool_name="create_reminder")

    input_data: dict[str, Any] = {
        "title": title.strip(),
        "scheduledAt": scheduled_at.strip(),
        "deliveryMethod": delivery_method,
    }

    if body:
        input_data["body"] = body.strip()
    if meeting_uuid:
        input_data["meetingUuid"] = meeting_uuid.strip()
    if task_uuid:
        input_data["taskUuid"] = task_uuid.strip()
    if record_id:
        input_data["recordId"] = record_id.strip()

    try:
        data = await execute_graphql(
            "CreateReminder",
            CREATE_REMINDER_MUTATION,
            {"input": input_data},
            tool_name="create_reminder",
        )
        reminder = data.get("createReminder")
        return {
            "success": True,
            "reminder": reminder,
        }
    except Exception as e:
        logger.error(f"Failed to create reminder: {e}")
        raise ToolError(
            f"Failed to create reminder: {str(e)}",
            tool_name="create_reminder",
        ) from e


@depends_on_client("graphql")
# @tool(
#     name="cancel_reminder",
#     label="Cancel Reminder",
#     description="Cancel a pending reminder. Only pending reminders can be cancelled.",
#     tags=["reminders", "cancel", "graphql"],
#     group="Reminders",
#     icon="bell",
#     icon_type="heroicon",
#     source_type="reminders",
# )
async def cancel_reminder(uuid: str) -> dict[str, Any]:
    """
    Cancel a pending reminder.

    Args:
        uuid: Reminder UUID to cancel (from list_reminders).

    Returns:
        dict: Cancelled reminder with updated status
    """
    if not uuid or not uuid.strip():
        raise ToolError("uuid is required", tool_name="cancel_reminder")

    try:
        data = await execute_graphql(
            "CancelReminder",
            CANCEL_REMINDER_MUTATION,
            {"uuid": uuid.strip()},
            tool_name="cancel_reminder",
        )
        reminder = data.get("cancelReminder")
        return {
            "success": True,
            "reminder": reminder,
        }
    except Exception as e:
        error_msg = str(e)
        if "not found" in error_msg.lower():
            raise ToolError(f"Reminder not found: {uuid}", tool_name="cancel_reminder") from e
        if "only cancel pending" in error_msg.lower():
            raise ToolError(
                "Can only cancel pending reminders",
                tool_name="cancel_reminder",
            ) from e
        logger.error(f"Failed to cancel reminder: {e}")
        raise ToolError(
            f"Failed to cancel reminder: {error_msg}",
            tool_name="cancel_reminder",
        ) from e
