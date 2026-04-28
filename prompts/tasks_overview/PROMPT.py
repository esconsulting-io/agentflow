"""
Tasks overview context block.

Provides a lightweight summary of the user's outstanding and overdue tasks.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from config.settings import MAIN_AGENT_NAME
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import SkipPromptBlockCache, prompt_block
from framework.utils.graphql_helper import execute_graphql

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
async def render() -> str:
    """Outstanding and overdue task counts for the current user."""
    # return_exceptions=True so one failing count doesn't strip the other
    # from the context block. A transient GraphQL failure should degrade
    # the block, not remove it entirely — but the degraded output must not
    # be written to the TTL cache.
    results = await asyncio.gather(
        _get_task_count(completed=False),
        _get_task_count(completed=False, overdue=True),
        return_exceptions=True,
    )
    outstanding_raw, overdue_raw = results
    dependency_failed = False
    if isinstance(outstanding_raw, BaseException):
        logger.warning(f"tasks_overview outstanding count failed: {outstanding_raw}")
        dependency_failed = True
        outstanding = 0
    else:
        outstanding = outstanding_raw
    if isinstance(overdue_raw, BaseException):
        logger.warning(f"tasks_overview overdue count failed: {overdue_raw}")
        dependency_failed = True
        overdue = 0
    else:
        overdue = overdue_raw

    if outstanding == 0:
        content = ""
        if dependency_failed:
            raise SkipPromptBlockCache(content, reason="tasks_overview dependency failure")
        return content

    lines = ["<tasks_overview>"]
    lines.append(f"  outstanding: {outstanding}")
    if overdue > 0:
        lines.append(f"  overdue: {overdue}")
    lines.append("</tasks_overview>")
    content = "\n".join(lines).strip()
    if dependency_failed:
        raise SkipPromptBlockCache(content, reason="tasks_overview dependency failure")
    return content
