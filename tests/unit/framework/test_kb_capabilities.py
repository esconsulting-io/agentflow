from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.endpoints.manifests import tools as manifest_tools
from framework.knowledge.kb_capabilities import (
    KB_CAPABILITY_CONFIG_KEY,
    KB_CAPABILITY_TOOL_NAMES,
    sync_knowledge_base_capability_assignments,
)
from framework.models.enums import ExecutionType
from framework.services.agent_tool_assignment_service import AgentToolAuthorityError, require_active_agent_tools


class _Result:
    def __init__(self, rowcount: int = 0) -> None:
        self.rowcount = rowcount


class _StatefulSession:
    """Small stateful DB double that evaluates the convergence behavior."""

    def __init__(self) -> None:
        self.agents = {"specialist": True, "main-agent": True}
        self.active_kbs: set[str] = set()
        self.catalog_tools = {name: f"tool-{name}" for name in KB_CAPABILITY_TOOL_NAMES}
        self.assignments: dict[tuple[str, str], dict[str, object]] = {}
        self._snapshot: tuple[set[str], dict[tuple[str, str], dict[str, object]]] | None = None

    def begin_owner_transaction(self) -> None:
        self._snapshot = (set(self.active_kbs), deepcopy(self.assignments))

    def assign_kb(self, agent_id: str, kb_id: str) -> None:
        self.active_kbs.add(agent_id)

    def rollback(self) -> None:
        assert self._snapshot is not None
        self.active_kbs, self.assignments = self._snapshot
        self._snapshot = None

    async def execute(self, statement, params=None):  # noqa: ANN001
        sql = str(statement)
        params = params or {}
        if "DELETE FROM agent_tools" in sql:
            requested_ids = params.get("agent_ids")
            for key, row in list(self.assignments.items()):
                agent_id, tool_name = key
                if (
                    row.get("assignment_source") == "system_default"
                    and row.get("config", {}).get(KB_CAPABILITY_CONFIG_KEY) is True
                    and tool_name in params["tool_names"]
                    and agent_id not in self.active_kbs
                    and (requested_ids is None or agent_id in requested_ids)
                ):
                    del self.assignments[key]
            return _Result(0)

        assert "INSERT INTO agent_tools" in sql
        requested_ids = params.get("agent_ids")
        target_agents = [
            agent_id
            for agent_id, active in self.agents.items()
            if active and agent_id in self.active_kbs and (requested_ids is None or agent_id in requested_ids)
        ]
        changed = 0
        for agent_id in target_agents:
            for tool_name in params["tool_names"]:
                key = (agent_id, tool_name)
                existing = self.assignments.get(key)
                if existing is None:
                    self.assignments[key] = {
                        "is_active": True,
                        "assignment_source": "system_default",
                        "config": {KB_CAPABILITY_CONFIG_KEY: True},
                    }
                    changed += 1
                elif existing["assignment_source"] == "system_default" and (
                    existing["config"].get(KB_CAPABILITY_CONFIG_KEY) is True or existing["is_active"] is not True
                ):
                    existing["is_active"] = True
                    changed += 1
        return _Result(changed)


@pytest.mark.asyncio
async def test_active_kb_specialist_gets_all_capabilities_and_user_disable_wins():
    session = _StatefulSession()
    session.assignments[("specialist", "retrieval")] = {
        "is_active": False,
        "assignment_source": "user",
        "config": {"disabled_reason": "user choice"},
    }
    session.begin_owner_transaction()
    session.assign_kb("specialist", "kb-1")

    await sync_knowledge_base_capability_assignments(session, agent_ids=["specialist"], session=session)

    specialist = {name: session.assignments[("specialist", name)] for name in KB_CAPABILITY_TOOL_NAMES}
    assert set(specialist) == set(KB_CAPABILITY_TOOL_NAMES)
    assert all(row["is_active"] is True for name, row in specialist.items() if name != "retrieval")
    assert specialist["retrieval"] == {
        "is_active": False,
        "assignment_source": "user",
        "config": {"disabled_reason": "user choice"},
    }


@pytest.mark.asyncio
async def test_no_kb_mainagent_keeps_decorator_defaults():
    session = _StatefulSession()
    session.assignments[("main-agent", "retrieval")] = {
        "is_active": True,
        "assignment_source": "system_default",
        "config": {"decorator": "default"},
    }

    await sync_knowledge_base_capability_assignments(session, agent_ids=["main-agent"], session=session)

    assert session.assignments[("main-agent", "retrieval")] == {
        "is_active": True,
        "assignment_source": "system_default",
        "config": {"decorator": "default"},
    }
    mainagent_tools = {tool_name for agent_id, tool_name in session.assignments if agent_id == "main-agent"}
    assert mainagent_tools == {"retrieval"}


@pytest.mark.asyncio
async def test_active_kb_reactivates_inactive_unmarked_system_default():
    session = _StatefulSession()
    session.assignments[("specialist", "retrieval")] = {
        "is_active": False,
        "assignment_source": "system_default",
        "config": {"decorator": "default"},
    }
    session.assign_kb("specialist", "kb-1")

    await sync_knowledge_base_capability_assignments(session, agent_ids=["specialist"], session=session)

    assert session.assignments[("specialist", "retrieval")] == {
        "is_active": True,
        "assignment_source": "system_default",
        "config": {"decorator": "default"},
    }


@pytest.mark.asyncio
async def test_owner_transaction_rollback_removes_kb_and_implied_tools_together():
    session = _StatefulSession()
    session.begin_owner_transaction()
    session.assign_kb("specialist", "kb-1")
    await sync_knowledge_base_capability_assignments(session, agent_ids=["specialist"], session=session)

    session.rollback()

    assert "specialist" not in session.active_kbs
    assert not any(agent_id == "specialist" for agent_id, _tool in session.assignments)


@pytest.mark.asyncio
async def test_unassign_removes_only_kb_owned_rows():
    session = _StatefulSession()
    session.begin_owner_transaction()
    session.assign_kb("specialist", "kb-1")
    await sync_knowledge_base_capability_assignments(session, agent_ids=["specialist"], session=session)

    session.active_kbs.clear()
    await sync_knowledge_base_capability_assignments(session, agent_ids=["specialist"], session=session)

    assert not any(agent_id == "specialist" for agent_id, _tool in session.assignments)


@pytest.mark.asyncio
async def test_converged_bundle_is_visible_to_manifest_and_direct_run_authority():
    session = _StatefulSession()
    session.assign_kb("specialist", "kb-1")
    await sync_knowledge_base_capability_assignments(session, agent_ids=["specialist"], session=session)

    class _Agent:
        tool_manager = SimpleNamespace(get_effective_approval_config=lambda _name: None)

        def get_tools(self):
            return [
                SimpleNamespace(
                    name=name,
                    role=ExecutionType.TOOL,
                    id=f"tool-{name}",
                    supports_async=False,
                    auth=None,
                    approval_config=None,
                    approval_condition=None,
                    automated_runs=True,
                )
                for name in KB_CAPABILITY_TOOL_NAMES
            ]

    manifest = manifest_tools(_Agent())
    assert {tool["name"] for tool in manifest} == set(KB_CAPABILITY_TOOL_NAMES)

    class _AuthorityResult:
        def fetchall(self):
            return [
                SimpleNamespace(
                    agent_id="specialist",
                    agent_name="Specialist",
                    tool_id=f"tool-{name}",
                    agent_updated_at="2026-07-13T00:00:00",
                    tool_name=name,
                    assignment_config={},
                    catalog_config={},
                    tool_contract={"source": "system", "function_code": None},
                )
                for name in KB_CAPABILITY_TOOL_NAMES
            ]

    class _AuthoritySession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def execute(self, *_args, **_kwargs):
            return _AuthorityResult()

    class _AuthorityDb:
        def async_session_factory(self):
            return _AuthoritySession()

    await require_active_agent_tools(_AuthorityDb(), "specialist", KB_CAPABILITY_TOOL_NAMES)


@pytest.mark.asyncio
async def test_direct_run_authority_rejects_user_disabled_capability():
    class _Result:
        def fetchall(self):
            return [
                SimpleNamespace(
                    agent_id="specialist",
                    agent_name="Specialist",
                    tool_id="tool-retrieval",
                    agent_updated_at="2026-07-13T00:00:00",
                    tool_name="retrieval",
                    assignment_config={},
                    catalog_config={},
                    tool_contract={"source": "system", "function_code": None},
                )
            ]

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def execute(self, *_args, **_kwargs):
            return _Result()

    class _Db:
        def async_session_factory(self):
            return _Session()

    with pytest.raises(AgentToolAuthorityError):
        await require_active_agent_tools(_Db(), "specialist", KB_CAPABILITY_TOOL_NAMES)
