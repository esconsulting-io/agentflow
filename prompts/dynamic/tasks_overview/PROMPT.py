"""Tasks overview context block.

Provides a lightweight summary of the user's assigned outstanding and overdue tasks.
"""

from __future__ import annotations

from datetime import datetime, timezone

from config.settings import MAIN_AGENT_NAME
from framework.context.tool_context import get_user_id
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import PromptBlockEmpty, SkipPromptBlockCache, prompt_block, wrap_prompt_block
from framework.services.graphql_client import GraphQLClientError
from framework.utils.graphql_helper import execute_graphql

logger = get_logger()

_TASKS_OVERVIEW_GRAPHQL_TIMEOUT_SEC = 1.5
_TASKS_OVERVIEW_GRAPHQL_MAX_ATTEMPTS = 1

_TASKS_OVERVIEW_QUERY = """\
query TasksOverview($outstandingQuery: QueryPayload, $overdueQuery: QueryPayload) {
  outstanding: tasks(query: $outstandingQuery) {
    pagination { total }
  }
  overdue: tasks(query: $overdueQuery) {
    pagination { total }
  }
}"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _current_user_task_query() -> dict[str, object]:
    user_id = get_user_id()
    if not isinstance(user_id, str) or not user_id:
        raise PromptBlockEmpty()
    return {
        "completed": False,
        "offset": 0,
        "limit": 1,
        "assignees": [user_id],
    }


def _task_total(response: dict[str, object], field: str) -> int:
    tasks = response.get(field)
    if not isinstance(tasks, dict):
        raise KeyError(f"{field}.pagination.total")
    pagination = tasks.get("pagination")
    if not isinstance(pagination, dict):
        raise KeyError(f"{field}.pagination.total")
    total = pagination.get("total")
    if type(total) is not int:
        raise TypeError(f"{field}.pagination.total must be an integer")
    return total


@prompt_block(
    name="tasks_overview",
    agents=[MAIN_AGENT_NAME, "TasksAgent"],
    ttl=300,
    agent_cache_scope="shared",
)
async def render() -> str:
    """Outstanding and overdue task counts assigned to the current user."""
    base_query = _current_user_task_query()
    variables = {
        "outstandingQuery": {**base_query},
        "overdueQuery": {
            **base_query,
            "dueAt": _now_iso(),
            "dueAtOperator": "before",
        },
    }
    try:
        response = await execute_graphql(
            "TasksOverview",
            _TASKS_OVERVIEW_QUERY,
            variables=variables,
            tool_name="tasks_overview",
            timeout=_TASKS_OVERVIEW_GRAPHQL_TIMEOUT_SEC,
            max_attempts=_TASKS_OVERVIEW_GRAPHQL_MAX_ATTEMPTS,
        )
        outstanding = _task_total(response, "outstanding")
        overdue = _task_total(response, "overdue")
    except (GraphQLClientError, KeyError, TypeError, ValueError) as exc:
        logger.warning(f"tasks_overview prompt block failed; skipping cache for this turn: {exc}")
        raise SkipPromptBlockCache("", reason="tasks_overview dependency failure") from exc

    if not outstanding:
        raise PromptBlockEmpty()

    body = f"  outstanding: {outstanding}"
    if overdue:
        body = f"{body}\n  overdue: {overdue}"
    return wrap_prompt_block("tasks_overview", body)
