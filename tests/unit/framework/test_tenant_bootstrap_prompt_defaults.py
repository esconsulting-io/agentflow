from __future__ import annotations

from types import SimpleNamespace

import pytest

from agentflow_core.bootstrap.tenant_bootstrap import (
    _prompt_snapshot_seeds,
    _retire_removed_system_skills,
)
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.database.base import PromptBlockDefinition
from agentflow_core.prompts.catalog import build_agent_prompt_block_catalog, project_prompt_block_ids
from agentflow_core.prompts.errors import PromptBlockContractError
from tests.fixtures.prompt_blocks import prompt_block_row
from tests.utils.postgresql_helpers import make_postgresql_db


class _FakeRowsResult:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None

    def one_or_none(self):
        if len(self._rows) > 1:
            raise AssertionError("Expected at most one row")
        return self.first()

    def scalar(self):
        row = self.first()
        if row is None:
            return None
        if isinstance(row, tuple):
            return row[0]
        return row

    def scalar_one_or_none(self):
        return self.one_or_none()


class _FakeSessionFactory:
    def __init__(self, session: object) -> None:
        self._session = session

    def __call__(self):
        return self._session


class _FakeRetireSystemSkillsSession:
    def __init__(self) -> None:
        self.execute_calls: list[dict[str, object]] = []
        self.commit_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt, params):
        self.execute_calls.append({"stmt": stmt, "params": params})
        return _FakeRowsResult([(2, 1)])

    async def commit(self):
        self.commit_count += 1


@pytest.mark.asyncio
async def test_upsert_agent_rejects_non_set_clear_none_keys():
    db = make_postgresql_db()

    with pytest.raises(TypeError, match=r"clear_none_keys must be a set\[str\]"):
        await AgentDefinitionStore(db).upsert_agent({"name": "MainAgent"}, clear_none_keys="true")  # type: ignore[arg-type]


async def test_retire_removed_system_skills_skips_empty_active_skill_ids():
    fake_session = _FakeRetireSystemSkillsSession()
    fake_db = SimpleNamespace(async_session_factory=_FakeSessionFactory(fake_session))

    retired = await _retire_removed_system_skills(fake_db, active_skill_ids=[])

    assert retired == 0
    assert fake_session.execute_calls == []
    assert fake_session.commit_count == 0


def test_bootstrap_preserves_private_instructions_only_for_their_existing_agent():
    agent = SimpleNamespace(
        id="advisor",
        name="Advisor",
        is_system_agent=False,
        configuration_source="tenant_custom",
        block_ids=["instructions"],
    )
    scope = {"provider": "standalone", "scope_type": "division", "scope_id": "west"}
    block = PromptBlockDefinition(
        name="instructions",
        description="Role",
        message="system",
        type="static",
        mode="cached",
        scope="conversation",
        tags=[],
        order=100,
        ttl=None,
        agents=[],
        owner_agent_id=agent.id,
        owner_scope=scope,
        body="West only",
        available=True,
        revision=1,
    )
    catalog = build_agent_prompt_block_catalog(agent_name=agent.name, owner_agent_id=agent.id, db_prompt_blocks=[block])
    assert all(item.id != block.name for item in catalog)
    for other in ("someone-else", None):
        with pytest.raises(PromptBlockContractError, match="unavailable"):
            _prompt_snapshot_seeds([agent], [block.model_copy(update={"owner_agent_id": other})], {})
    (seed,) = _prompt_snapshot_seeds([agent], [block], {})
    saved = next(row for row in seed["snapshot_blocks"] if row["block_id"] == block.name)
    assert (saved["body"], saved["owner_scope"]) == (block.body, scope)


def test_missing_runtime_builder_preserves_custom_snapshot_and_allows_repair():
    agent = SimpleNamespace(
        id="advisor",
        name="Advisor",
        is_system_agent=False,
        configuration_source="tenant_custom",
        block_ids=["instructions", "removed_context"],
    )
    rows = [
        prompt_block_row("instructions", body="Keep this"),
        prompt_block_row("removed_context", type="dynamic"),
    ]
    catalog = build_agent_prompt_block_catalog(agent_name=agent.name, owner_agent_id=agent.id, db_prompt_blocks=rows)
    assert not next(item for item in catalog if item.id == "removed_context").available
    with pytest.raises(PromptBlockContractError, match="cannot include disabled blocks"):
        project_prompt_block_ids(catalog, agent.block_ids)
    assert _prompt_snapshot_seeds([agent], rows, {}) == []
    agent.block_ids = ["instructions"]
    (seed,) = _prompt_snapshot_seeds([agent], rows, {})
    assert seed["block_ids"] == ["instructions"]
    assert next(row for row in seed["snapshot_blocks"] if row["block_id"] == "instructions")["body"] == "Keep this"
