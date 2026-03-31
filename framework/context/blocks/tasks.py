"""
Tasks overview context block.

Provides a lightweight summary of the user's outstanding and overdue tasks.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from config.settings import MASTER_AGENT_NAME
from framework.context.engine import context_block
from framework.logging.enhanced_logger import get_logger
from tools.internal.graphql_helper import execute_graphql

logger = get_logger()

_TASKS_COUNT_QUERY = """\
query TasksQuery($query: QueryPayload) {
  tasks(query: $query) {
    pagination { total }
  }
}"""


async def _get_task_count(completed: bool, overdue: bool = False) -> int:
    variables: dict = {"query": {"completed": completed, "offset": 0}}
    if overdue:
        variables["query"]["dueAtLowerBound"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        variables["query"]["dueAtOperator"] = "before"

    data = await execute_graphql(
        "TasksQuery", _TASKS_COUNT_QUERY, variables=variables, tool_name="tasks_overview",
    )
    return (data or {}).get("tasks", {}).get("pagination", {}).get("total", 0)


@context_block(
    agent=[MASTER_AGENT_NAME, "TasksAgent"],
    name="tasks_overview",
)
async def build_tasks_overview_block() -> str:
    """Outstanding and overdue task counts for the current user."""
    try:
        outstanding, overdue = await asyncio.gather(
            _get_task_count(completed=False),
            _get_task_count(completed=False, overdue=True),
        )

        if outstanding == 0:
            return ""

        lines = ["<tasks_overview>"]
        lines.append(f"  outstanding: {outstanding}")
        if overdue > 0:
            lines.append(f"  overdue: {overdue}")
        lines.append("</tasks_overview>")
        return "\n".join(lines).strip()
    except Exception as e:
        logger.warning("Failed to build tasks overview block: %s", e)
        return ""
