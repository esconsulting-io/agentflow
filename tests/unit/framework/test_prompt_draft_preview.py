"""Lightweight previews must render draft mutations without publishing them."""

from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException
import pytest

from app.endpoints import prompts as endpoints
from app.endpoints.shared import PromptConfigurationDraft
from framework.database.base import PromptBlockData
from framework.models.enums import ExecutionType
from framework.prompts.db_blocks import prompt_block_data_to_dict
from framework.services import prompt_config_service

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.mock_only]


def _row(name: str, body: str, *, owner: str | None = "agent-1", dynamic: bool = False) -> PromptBlockData:
    now = datetime(2026, 10, 13, tzinfo=timezone.utc)
    return PromptBlockData(
        id=f"{owner or 'shared'}:{name}",
        name=name,
        description="Preview guidance",
        body=body,
        type="dynamic" if dynamic else "static",
        message="system",
        mode="cached",
        scope="conversation",
        tags=[],
        order=10,
        ttl=None,
        agents=["PreviewAgent"] if owner is None else [],
        owner_agent_id=owner,
        enabled=True,
        revision=3,
        created_at=now,
        updated_at=now,
    )


@pytest.fixture
def preview_db(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    db = SimpleNamespace(list_prompt_blocks=AsyncMock(), publish_tenant_prompt_config=AsyncMock())
    monkeypatch.setattr(prompt_config_service, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(
        endpoints, "get_prompt_config_service", AsyncMock(return_value=prompt_config_service.PromptConfigService())
    )

    async def load(*_args, **_kwargs):
        return [prompt_block_data_to_dict(row, include_body=True) for row in db.list_prompt_blocks.return_value]

    monkeypatch.setattr(endpoints, "load_db_prompt_blocks", load)
    agent = SimpleNamespace(
        name="PreviewAgent",
        role=ExecutionType.AGENT,
        _db_agent_id="agent-1",
        bind_runtime_artifact_types=AsyncMock(return_value=frozenset()),
        resolve_selected_tool_names=Mock(return_value=set()),
    )
    monkeypatch.setattr(endpoints, "get_agent_by_id", AsyncMock(return_value=agent))
    subagent = SimpleNamespace(**{**vars(agent), "role": ExecutionType.SUB_AGENT})
    monkeypatch.setattr(endpoints, "_require_prompt_sub_agent", AsyncMock(return_value=subagent))
    return db


async def _preview(subagent: bool, draft: PromptConfigurationDraft) -> dict:
    if subagent:
        return await endpoints.get_subagent_prompt_preview("parent-1", "agent-1", draft)
    return await endpoints.get_prompt_preview("agent-1", draft)


@pytest.mark.parametrize("subagent", [False, True])
@pytest.mark.parametrize("dynamic", [False, True])
@pytest.mark.parametrize("count", [1, 25])
async def test_preview_renders_each_latest_update_without_writes(preview_db, subagent, dynamic, count):
    rows = [_row(f"preview_{i}", f"Saved body {i}", dynamic=dynamic) for i in range(count)]
    preview_db.list_prompt_blocks.return_value = rows
    saved = deepcopy(rows)
    for edit in ("First staged body", "UPDATED AGAIN FOR TESTING"):
        draft = PromptConfigurationDraft(
            block_ids=[row.name for row in rows],
            block_mutations=[
                {"action": "update", "block_id": row.name, "body": f"{edit} {i}", "expected_revision": 3}
                for i, row in enumerate(rows)
            ],
        )
        result = await _preview(subagent, draft)
        for i in range(count):
            assert f"{edit} {i}" in result["full_prompt"]
            assert f"Saved body {i}" not in result["full_prompt"]
    assert rows == saved
    # One bulk read per preview, independent of mutation cardinality.
    assert preview_db.list_prompt_blocks.await_count == 2
    preview_db.publish_tenant_prompt_config.assert_not_awaited()


@pytest.mark.parametrize("subagent", [False, True])
@pytest.mark.parametrize("action", ["create", "reset"])
async def test_preview_renders_create_and_reset_without_publishing(preview_db, subagent, action):
    rows = [_row("preview_role", "Shared baseline", owner=None), _row("preview_role", "Saved override")]
    preview_db.list_prompt_blocks.return_value = rows
    saved = deepcopy(rows)
    if action == "create":
        mutation = {
            "action": "create",
            "block_id": "preview_new",
            "body": "Unsaved new body",
            "block_type": "static",
            "description": "New guidance",
            "message": "system",
            "mode": "cached",
            "scope": "conversation",
            "tags": [],
        }
        selected, expected, excluded = ["preview_new", "preview_role"], "Unsaved new body", "Shared baseline"
    else:
        mutation = {"action": "reset", "block_id": "preview_role", "expected_revision": 3}
        selected, expected, excluded = ["preview_role"], "Shared baseline", "Saved override"
    result = await _preview(subagent, PromptConfigurationDraft(block_ids=selected, block_mutations=[mutation]))
    assert expected in result["full_prompt"]
    assert excluded not in result["full_prompt"]
    assert rows == saved
    preview_db.publish_tenant_prompt_config.assert_not_awaited()


@pytest.mark.parametrize("subagent", [False, True])
async def test_preview_rejects_unknown_updates_as_a_client_error(preview_db, subagent):
    preview_db.list_prompt_blocks.return_value = []
    with pytest.raises(HTTPException) as error:
        await _preview(
            subagent,
            PromptConfigurationDraft(
                block_ids=["missing_preview"],
                block_mutations=[{"action": "update", "block_id": "missing_preview", "body": "Invalid body"}],
            ),
        )
    assert error.value.status_code == 400
    assert error.value.detail["message"] == "Invalid prompt block mutation"
    preview_db.publish_tenant_prompt_config.assert_not_awaited()
