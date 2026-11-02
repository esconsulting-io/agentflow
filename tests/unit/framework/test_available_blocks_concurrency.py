"""Concurrency tests for available_skills / available_artifacts /
available_knowledge_bases prompt blocks.

These blocks read both the agent_id and the per-call scope from contextvars
that are bound per-async-task. The load-bearing guarantee is that two
parallel chat/journey invocations with different scopes must each render
their own narrowed XML — no crosstalk via the module-level prompt registry
or any shared cache.

We mock ``list_skills`` / ``list_artifacts`` / ``list_knowledge_bases`` to
assert that whatever ``scope`` value reaches the data layer matches the
contextvar set by THIS task, regardless of what the sibling task sets.
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from framework.context.tool_context import (
    clear_context,
    set_agent_id,
    set_artifacts,
    set_is_tenant_admin,
    set_knowledge_bases,
    set_skills,
    set_tenant_context,
)
from tests.fixtures.runtime_resources import bind_runtime_artifact_types_fixture

pytestmark = [pytest.mark.mock_only, pytest.mark.unit]


@pytest.fixture(autouse=True)
def _isolate_context():
    clear_context()
    yield
    clear_context()


@pytest.fixture
def _bind_tenant():
    # The available_* blocks no-op when no agent is bound; tenant context is
    # required by downstream DB plumbing in the mocks below.
    set_tenant_context("tenant-test")


async def _render_in_task(
    *,
    block_module,
    agent_id: str,
    scope_setter,
    scope: list[str],
    settle_ms: int,
    captured: dict[str, list],
) -> str:
    """Bind contextvars in this task, sleep to allow interleaving, then render.

    The mocks below return empty catalogs, so ``render()`` raises
    ``PromptBlockEmpty``. The concurrency assertions below only inspect the
    ``scope`` value that reached ``list_<r>s`` — empty-state signal is
    swallowed here so the gather doesn't tear down sibling tasks.
    """
    from framework.prompts.block_registry import PromptBlockEmpty

    set_tenant_context("tenant-test")
    set_agent_id(agent_id)
    scope_setter(scope)
    await asyncio.sleep(settle_ms / 1000.0)
    captured.setdefault("scopes_observed", []).append(list(scope))
    try:
        return await block_module.render()
    except PromptBlockEmpty:
        return ""


class TestAvailableSkillsConcurrency:
    def test_scope_key_separates_agent_catalogs_when_scope_unset(self, _bind_tenant):
        from framework.prompts.block_registry import prompt_block_registry

        registration = prompt_block_registry.get_block("available_skills")
        assert registration is not None
        assert registration.scope_key is not None
        set_agent_id("agent-a")
        agent_a_key = registration.scope_key()
        set_agent_id("agent-b")
        agent_b_key = registration.scope_key()

        assert agent_a_key != agent_b_key
        assert agent_a_key.startswith("agent:agent-a:")
        assert agent_b_key.startswith("agent:agent-b:")

    @pytest.mark.asyncio
    async def test_parallel_tasks_get_their_own_scope(self, _bind_tenant):
        from framework.prompts import catalog_block
        from prompts.dynamic.available_skills import PROMPT as block_module

        observed_scopes: list[list[str] | None] = []
        bind_runtime_artifact_types_fixture(frozenset())

        async def _list_skills(*, db, agent_id, scope, goal_mode_active=False, tool_names=None):
            observed_scopes.append(list(scope) if scope is not None else None)
            return []

        captured: dict[str, list] = {}
        with (
            patch.object(block_module, "list_runtime_skills", side_effect=_list_skills),
            patch.object(catalog_block, "get_database", return_value=object()),
        ):
            await asyncio.gather(
                asyncio.create_task(
                    _render_in_task(
                        block_module=block_module,
                        agent_id="agent-x",
                        scope_setter=set_skills,
                        scope=["task-a-skill"],
                        settle_ms=10,
                        captured=captured,
                    )
                ),
                asyncio.create_task(
                    _render_in_task(
                        block_module=block_module,
                        agent_id="agent-x",
                        scope_setter=set_skills,
                        scope=["task-b-1", "task-b-2"],
                        settle_ms=5,
                        captured=captured,
                    )
                ),
            )

        # Each task's renderer must see its own scope. Order of arrival is
        # whichever sleep finished first; the SET of observed scopes is what
        # matters.
        assert sorted(map(tuple, observed_scopes)) == sorted([("task-a-skill",), ("task-b-1", "task-b-2")])

    @pytest.mark.asyncio
    async def test_unbound_agent_id_short_circuits(self, _bind_tenant):
        from framework.prompts.block_registry import PromptBlockEmpty
        from prompts.dynamic.available_skills import PROMPT as block_module

        bind_runtime_artifact_types_fixture(frozenset())
        # No set_agent_id() — block must signal empty without touching the DB.
        with (
            patch.object(block_module, "list_runtime_skills", side_effect=AssertionError("DB must not be hit")),
            pytest.raises(PromptBlockEmpty),
        ):
            await block_module.render()


class TestAvailableArtifactsConcurrency:
    def test_scope_key_separates_agent_catalogs_when_scope_unset(self, _bind_tenant):
        from framework.prompts.block_registry import prompt_block_registry

        registration = prompt_block_registry.get_block("available_artifacts")
        assert registration is not None
        assert registration.scope_key is not None
        set_agent_id("agent-a")
        agent_a_key = registration.scope_key()
        set_agent_id("agent-b")
        agent_b_key = registration.scope_key()

        assert agent_a_key != agent_b_key
        assert agent_a_key.startswith("agent:agent-a:")
        assert agent_b_key.startswith("agent:agent-b:")

    @pytest.mark.asyncio
    async def test_parallel_tasks_get_their_own_scope(self, _bind_tenant):
        from framework.prompts import catalog_block
        from prompts.dynamic.available_artifacts import PROMPT as block_module

        observed_scopes: list[list[str] | None] = []

        async def _list_artifacts(*, db, agent_id, scope):
            observed_scopes.append(list(scope) if scope is not None else None)
            return []

        captured: dict[str, list] = {}
        with (
            patch.object(block_module, "list_runtime_artifacts", side_effect=_list_artifacts),
            patch.object(catalog_block, "get_database", return_value=object()),
        ):
            await asyncio.gather(
                asyncio.create_task(
                    _render_in_task(
                        block_module=block_module,
                        agent_id="agent-x",
                        scope_setter=set_artifacts,
                        scope=["draft_email"],
                        settle_ms=10,
                        captured=captured,
                    )
                ),
                asyncio.create_task(
                    _render_in_task(
                        block_module=block_module,
                        agent_id="agent-x",
                        scope_setter=set_artifacts,
                        scope=["report", "calendar"],
                        settle_ms=5,
                        captured=captured,
                    )
                ),
            )

        assert sorted(map(tuple, observed_scopes)) == sorted([("draft_email",), ("report", "calendar")])


class TestAvailableKnowledgeBasesConcurrency:
    def test_scope_key_separates_admin_and_user_catalogs(self, _bind_tenant):
        from prompts.dynamic.available_knowledge_bases import PROMPT as block_module

        set_knowledge_bases(["kb-1"])
        user_key = block_module._knowledge_base_scope_key()
        set_is_tenant_admin(True)
        admin_key = block_module._knowledge_base_scope_key()

        assert user_key != admin_key
        assert user_key.startswith("user:")
        assert admin_key.startswith("admin:")

    @pytest.mark.asyncio
    async def test_parallel_tasks_get_their_own_scope(self, _bind_tenant):
        from framework.prompts import catalog_block
        from prompts.dynamic.available_knowledge_bases import PROMPT as block_module

        observed_scopes: list[list[str] | None] = []

        async def _list_knowledge_bases(*, db, agent_id, scope, enforce_read_policy=False):
            assert enforce_read_policy is True
            observed_scopes.append(list(scope) if scope is not None else None)
            return []

        captured: dict[str, list] = {}
        with (
            patch.object(block_module, "list_knowledge_bases", side_effect=_list_knowledge_bases),
            patch.object(catalog_block, "get_database", return_value=object()),
        ):
            await asyncio.gather(
                asyncio.create_task(
                    _render_in_task(
                        block_module=block_module,
                        agent_id="agent-x",
                        scope_setter=set_knowledge_bases,
                        scope=["kb-uuid-a"],
                        settle_ms=10,
                        captured=captured,
                    )
                ),
                asyncio.create_task(
                    _render_in_task(
                        block_module=block_module,
                        agent_id="agent-x",
                        scope_setter=set_knowledge_bases,
                        scope=["kb-uuid-b", "kb-uuid-c"],
                        settle_ms=5,
                        captured=captured,
                    )
                ),
            )

        assert sorted(map(tuple, observed_scopes)) == sorted([("kb-uuid-a",), ("kb-uuid-b", "kb-uuid-c")])
