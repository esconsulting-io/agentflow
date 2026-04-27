from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.bootstrap.tenant_bootstrap import _sync_prompt_defaults, bootstrap_tenant


@dataclass
class _ExecResult:
    rowcount: int = 0


class _FakeRowsResult:
    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)


class _FakePromptSyncSession:
    def __init__(self, *, rows: list[SimpleNamespace], insert_rowcounts: list[int]) -> None:
        self._rows = rows
        self._insert_rowcounts = insert_rowcounts
        self.execute_calls: list[dict[str, object]] = []
        self.commit_count = 0
        self._insert_idx = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt, params):
        self.execute_calls.append({"stmt": stmt, "params": params})
        sql = str(stmt)
        if "SELECT id, name FROM agents" in sql:
            return _FakeRowsResult(self._rows)

        if self._insert_idx >= len(self._insert_rowcounts):
            raise AssertionError("Unexpected INSERT execute call count")
        rowcount = self._insert_rowcounts[self._insert_idx]
        self._insert_idx += 1
        return _ExecResult(rowcount=rowcount)

    async def commit(self):
        self.commit_count += 1


class _FakeSessionFactory:
    def __init__(self, session: _FakePromptSyncSession) -> None:
        self._session = session

    def __call__(self):
        return self._session


@pytest.mark.asyncio
async def test_sync_prompt_defaults_seeds_only_existing_system_agents(monkeypatch):
    class _ConfiguredAgent:
        _agent_config = SimpleNamespace(name="MainAgent")

    class _MissingInDbAgent:
        _agent_config = SimpleNamespace(name="GhostAgent")

    fake_session = _FakePromptSyncSession(
        rows=[SimpleNamespace(name="MainAgent", id="agent-main-1")],
        insert_rowcounts=[1],
    )
    fake_db = SimpleNamespace(async_session_factory=_FakeSessionFactory(fake_session))

    monkeypatch.setattr(
        "framework.bootstrap.tenant_bootstrap.AgentFactory.list_implementations",
        lambda: {
            "MainAgent": _ConfiguredAgent,
            "GhostAgent": _MissingInDbAgent,
        },
    )
    monkeypatch.setattr(
        "framework.prompts.agent_blocks.get_agent_blocks",
        lambda agent_name: [f"{agent_name.lower()}-role", "shared-capabilities"],
    )

    seeded = await _sync_prompt_defaults(fake_db)

    assert seeded == 1
    assert fake_session.commit_count == 1
    assert len(fake_session.execute_calls) == 2
    assert fake_session.execute_calls[0]["params"] == {"names": ["MainAgent", "GhostAgent"]}
    assert fake_session.execute_calls[1]["params"] == {
        "agent_id": "agent-main-1",
        "block_ids": '["mainagent-role", "shared-capabilities"]',
    }


@pytest.mark.asyncio
async def test_bootstrap_tenant_collects_prompt_default_sync_errors():
    class _FakeDb:
        pass

    async def _ok_int(*_args, **_kwargs):
        return 1

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("prompt default write failed")

    async def _ok_pair(*_args, **_kwargs):
        return 1, 1

    with (
        patch("framework.bootstrap.tenant_bootstrap._upsert_system_agents", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._delete_orphaned_system_agents", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_relationships", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_resource_catalog", _ok_pair),
        patch("framework.bootstrap.tenant_bootstrap._sync_counts", _ok_int),
        patch("framework.bootstrap.tenant_bootstrap._sync_prompt_defaults", _boom),
        patch(
            "framework.knowledge.system_kbs.sync_system_kbs",
            new=AsyncMock(return_value={"kbs_upserted": 2}),
        ),
    ):
        result = await bootstrap_tenant(_FakeDb())

    assert result.agents_upserted == 1
    assert result.orphans_deleted == 1
    assert result.relationships_synced == 1
    assert result.kbs_synced == 2
    assert result.counts_updated == 1
    assert result.prompt_defaults_seeded == 0
    assert any("Prompt default sync failed: prompt default write failed" in err for err in result.errors)
