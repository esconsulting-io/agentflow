"""PROMPT.py — pipeline-based dynamic block template (copy-from-template only).

Copy this folder to ``prompts/dynamic/<your_block_name>/`` and:
1. Uncomment the ``@prompt_block`` decorator below; while commented, this file
   does nothing if imported directly outside of discovery.
2. Replace the GraphQL query and variables with the data your block needs.
3. Update the ``render`` Jinja2 template (or pass a callable) to format the body.
4. Adjust ``skip_when`` so the block omits itself when there is nothing to say.
5. Pick the agents that should see this block via ``agents=[...]``.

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

_ACCOUNTS_COUNT_QUERY = """\
query SearchSynclyAccounts($input: SynclyAccountSearchInput!) {
  searchSynclyAccounts(input: $input) {
    pagination { total }
  }
}"""


# When copying this template, uncomment the decorator below and rename
# ``name``, the function, and any variables to match your block.
#
# @prompt_block(
#     name="accounts_overview",
#     agents=[MAIN_AGENT_NAME],
#     ttl=300,
# )
async def render() -> str:
    """Total account count visible to the current user."""
    return await pipeline(
        sources={
            "accounts": gql(
                _ACCOUNTS_COUNT_QUERY,
                operation_name="SearchSynclyAccounts",
                variables={"input": {"limit": 1}},
                path="searchSynclyAccounts.pagination.total",
                tool_name="accounts_overview",
            ),
        },
        skip_when=lambda d: not d.accounts,
        render="accounts: {{ accounts }}",
    )
