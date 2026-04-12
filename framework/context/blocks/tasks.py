"""
Tasks overview context block.

Provides a lightweight summary of the user's outstanding and overdue tasks.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from config.settings import MAIN_AGENT_NAME
from framework.prompts.block_registry import prompt_block
from tools.internal.graphql_helper import execute_graphql

_TASKS_COUNT_QUERY = """\
query TasksQuery($query: QueryPayload) {
  tasks(query: $query) {
    pagination { total }
  }
}"""


async def _get_task_count(completed: bool, overdue: bool = False) -> int:
    variables: dict = {"query": {"completed": completed, "offset": 0}}
    if overdue:
        variables["query"]["dueAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        variables["query"]["dueAtOperator"] = "before"

    data = await execute_graphql(
        "TasksQuery",
        _TASKS_COUNT_QUERY,
        variables=variables,
        tool_name="tasks_overview",
    )
    return (data or {}).get("tasks", {}).get("pagination", {}).get("total", 0)


@prompt_block(
    name="tasks_overview",
    agent=[MAIN_AGENT_NAME, "TasksAgent"],
    tier="session",
    ttl=300,
)
async def build_tasks_overview_block() -> str:
    """Outstanding and overdue task counts for the current user."""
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
