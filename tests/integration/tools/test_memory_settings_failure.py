"""Settings storage failures use the same public error vocabulary as memory storage failures."""

import json

import pytest

from tests.integration.tools.memory_wiki_harness import Tenant, error_summary, tool_error
from tools.memory.memory_tools import recall_memory, save_memory

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio(loop_scope="module")]


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [(save_memory, {"content": "A durable fact.", "kind": "archival"}), (recall_memory, {"query": "A fact"})],
)
async def test_memory_settings_storage_failure_is_typed_and_does_not_dispatch(tenant: Tenant, tool, arguments) -> None:
    await tenant.sql("ALTER TABLE user_settings RENAME TO user_settings_unavailable")
    try:
        error = tool_error(await tenant.run(tool, arguments))
    finally:
        await tenant.sql("ALTER TABLE user_settings_unavailable RENAME TO user_settings")

    assert error_summary(error) == (
        "STORAGE_UNAVAILABLE",
        "Memory settings could not be loaded because of a database error; do not retry in this turn.",
        False,
    )
    assert "SELECT" not in json.dumps(error)
    assert tenant.provider.requests == []
