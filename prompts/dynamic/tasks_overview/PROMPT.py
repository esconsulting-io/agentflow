"""Tasks overview context block.

Provides a lightweight summary of the user's outstanding and overdue tasks.
"""

from __future__ import annotations

from datetime import datetime, timezone

from config.settings import MAIN_AGENT_NAME
from framework.prompts.block_registry import prompt_block
from framework.prompts.data import gql, pipeline

_TASKS_COUNT_QUERY = """\
query TasksQuery($query: QueryPayload) {
  tasks(query: $query) {
    pagination { total }
  }
}"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


@prompt_block(
    name="tasks_overview",
    agents=[MAIN_AGENT_NAME, "TasksAgent"],
    ttl=300,
)
async def render() -> str:
    """Outstanding and overdue task counts for the current user."""
    return await pipeline(
        sources={
            "outstanding": gql(
                _TASKS_COUNT_QUERY,
                operation_name="TasksQuery",
                variables={"query": {"completed": False, "offset": 0}},
                path="tasks.pagination.total",
                tool_name="tasks_overview",
            ),
            "overdue": gql(
                _TASKS_COUNT_QUERY,
                operation_name="TasksQuery",
                variables={
                    "query": {
                        "completed": False,
                        "offset": 0,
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
