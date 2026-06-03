"""PROMPT.py — pipeline-based dynamic block template (copy-from-template only).

Copy this folder to ``prompts/dynamic/<your_block_name>/`` and:
1. Uncomment the ``@prompt_block`` decorator below; while commented, this file
   does nothing if imported directly outside of discovery.
2. Replace the GraphQL query and variables with the data your block needs.
3. Give each Source a clear key; those keys become fields on the render data.
4. Update the ``render`` Jinja2 template (or pass a callable) to format the body.
5. Adjust ``skip_when`` so the block omits itself when there is nothing useful
   to say.
6. Pick the agents that should see this block via ``agents=[...]``.

The pipeline runs every Source in parallel, raises ``PromptBlockEmpty`` when
``skip_when`` is True, raises ``SkipPromptBlockCache`` on partial dependency
failure (degraded body returned this turn but not cached), and auto-wraps the
rendered body with ``<your_block_name>...</your_block_name>``.

Use plain ``@prompt_block`` (no pipeline) when the block reads a contextvar,
formats a constant string, or otherwise does not fetch external data.
"""

from __future__ import annotations

from config.settings import MAIN_AGENT_NAME  # noqa: F401 — referenced by the commented decorator example below
from framework.prompts.block_registry import prompt_block  # noqa: F401 — used after uncommenting decorator
from framework.prompts.data import gql, pipeline

_WORKSPACE_METRICS_QUERY = """\
query WorkspaceMetrics($input: WorkspaceMetricsInput!) {
  workspaceMetrics(input: $input) {
    openItems
    overdueItems
    updatedAt
  }
}"""


# When copying this template, uncomment the decorator below and rename
# ``name``, the function, and any variables to match your block.
#
# @prompt_block(
#     name="workspace_metrics",
#     agents=[MAIN_AGENT_NAME],
#     ttl=300,
# )
async def render() -> str:
    """Render a short workspace metrics summary for the current request."""
    return await pipeline(
        sources={
            "metrics": gql(
                _WORKSPACE_METRICS_QUERY,
                operation_name="WorkspaceMetrics",
                variables={"input": {"limit": 10}},
                path="workspaceMetrics",
                tool_name="workspace_metrics",
            ),
        },
        skip_when=lambda d: not d.metrics,
        render=(
            "Workspace metrics:\n"
            "- Open items: {{ metrics.openItems }}\n"
            "- Overdue items: {{ metrics.overdueItems }}\n"
            "- Last updated: {{ metrics.updatedAt }}"
        ),
    )
