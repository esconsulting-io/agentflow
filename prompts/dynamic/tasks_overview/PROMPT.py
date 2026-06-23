"""Tasks overview context block.

Provides a lightweight summary of the user's assigned outstanding and overdue tasks.
"""

from __future__ import annotations

from datetime import datetime, timezone

from config.settings import MAIN_AGENT_NAME
from framework.context.tool_context import get_user_id
from framework.prompts.block_registry import PromptBlockEmpty, prompt_block
from framework.prompts.data import gql, pipeline

_TASKS_COUNT_QUERY = """\
query TasksQuery($query: QueryPayload) {
  tasks(query: $query) {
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


@prompt_block(
    name="tasks_overview",
    agents=[MAIN_AGENT_NAME, "TasksAgent"],
    ttl=300,
    agent_cache_scope="shared",
)
async def render() -> str:
    """Outstanding and overdue task counts assigned to the current user."""
    base_query = _current_user_task_query()
    return await pipeline(
        sources={
            "outstanding": gql(
                _TASKS_COUNT_QUERY,
                operation_name="TasksQuery",
                variables={"query": {**base_query}},
                path="tasks.pagination.total",
                tool_name="tasks_overview",
            ),
            "overdue": gql(
                _TASKS_COUNT_QUERY,
                operation_name="TasksQuery",
                variables={
                    "query": {
                        **base_query,
                        "dueAt": _now_iso(),
                        "dueAtOperator": "before",
                    }
                },
                path="tasks.pagination.total",
                tool_name="tasks_overview",
            ),
        },
        skip_when=lambda d: not d.outstanding,
        render="""\
  outstanding: {{ outstanding }}
{%- if overdue %}
  overdue: {{ overdue }}
{%- endif %}""",
    )
