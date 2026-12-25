from __future__ import annotations

from types import SimpleNamespace

import pytest

from agentflow_core.agents._prompt_mixin import PromptMixin
from agentflow_core.context.tool_context import clear_context, get_artifacts, get_knowledge_bases, get_skills
from agentflow_core.evals.context import active_prompt_eval_environment
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.models.executable import ExecutionContext
from agentflow_core.prompts.block_registry import prompt_block_registry


class _PromptHost(PromptMixin):
    def __init__(self) -> None:
        self.name = "MainAgent"
        self.role = ExecutionType.AGENT
        self._db_agent_id = "MainAgent"
        self.config = SimpleNamespace(id=None, voice=None, style=None, verbosity=None)


@pytest.mark.asyncio
async def test_prepare_request_context_binds_resource_scopes_before_dynamic_blocks(monkeypatch):
    seen: dict[str, object] = {}

    async def _build_blocks(*_args, **_kwargs):
        seen["knowledge_bases"] = get_knowledge_bases()
        seen["skills"] = get_skills()
        seen["artifacts"] = get_artifacts()
        seen["eval_environment"] = active_prompt_eval_environment()
        return {}

    clear_context()
    monkeypatch.setattr(prompt_block_registry, "build_blocks", _build_blocks)

    try:
        await _PromptHost().prepare_request_context(
            RuntimeContext(
                memory_enabled=True,
                knowledge_bases=[],
                skills=["brand"],
                artifacts=[],
                eval_environment="generic",
                memory_policy=MemoryPolicy(),
            ),
            ExecutionContext(call_id="call_1"),
        )
    finally:
        clear_context()

    assert seen == {
        "knowledge_bases": [],
        "skills": ["brand"],
        "artifacts": [],
        "eval_environment": "generic",
    }


async def test_catalog_updates_keep_custom_disabled_and_user_placed_blocks_and_unknown_legacy_receipts(
    monkeypatch, tmp_path, isolated_prompt_block_registry
):
    from agentflow_core.content_sources import ContentSource
    from agentflow_core.database.base import PromptBlockDefinition
    from agentflow_core.execution.runtime_context import StoredSystemPrompt
    from agentflow_core.prompts.block_registry import prompt_block
    from agentflow_core.prompts.catalog import managed_system_block_names
    from agentflow_core.prompts.resource_catalog_deltas import RESOURCE_CATALOG_NAMES, append_frozen_catalog_updates

    prompt_block_registry.restore({})
    names = ["available_artifacts", "available_skills", "available_knowledge_bases"]

    async def must_not_build():
        pytest.fail("Custom/disabled/user-placed catalogs must not call the Core catalog builder")

    for name in names:
        prompt_block(name=name, agents=["MainAgent"], configurable=True)(must_not_build)
        prompt_block_registry.get_block(name)._content_source = ContentSource("framework", tmp_path / name)

    def selected(overrides, config=None):
        return managed_system_block_names(
            candidates=RESOURCE_CATALOG_NAMES,
            agent_name="MainAgent",
            role=ExecutionType.AGENT,
            prompt_config={"block_ids": names} if config is None else config,
            overrides=overrides,
            db_blocks=[],
        )

    assert set(selected({})) == set(names)
    assert selected({}, {"block_ids": []}) == []
    shared = {
        "description": "Fixture",
        "message": "system",
        "type": "dynamic",
        "mode": "cached",
        "scope": "conversation",
        "tags": [],
        "order": None,
        "ttl": None,
        "agents": ["MainAgent"],
        "owner_agent_id": None,
        "owner_scope": None,
        "body": None,
        "available": True,
        "revision": 1,
    }
    overrides = {
        "available_skills": PromptBlockDefinition(
            name="available_skills", **(shared | {"body": "Tenant's custom catalog."})
        ),
        "available_artifacts": PromptBlockDefinition(name="available_artifacts", **(shared | {"available": False})),
        "available_knowledge_bases": PromptBlockDefinition(
            name="available_knowledge_bases", **(shared | {"message": "user"})
        ),
    }
    assert selected(overrides, {"block_ids": ["available_skills", "available_knowledge_bases"]}) == []
    prompt_block_registry.get_block("available_skills")._content_source = ContentSource("base", tmp_path / "base")
    assert "available_skills" not in selected({})
    legacy = RuntimeContext(
        memory_enabled=False,
        stored_system_prompt=StoredSystemPrompt(
            content="An older custom prefix.",
            cache_breakpoint_offsets=(),
            block_names=(),
        ),
    )
    await append_frozen_catalog_updates(legacy, names, agent_name="test-agent", timeout=1)
    assert legacy.stored_system_prompt.content == "An older custom prefix."
    assert legacy.user_prompt_reminder_blocks == []


async def test_frozen_company_refresh_passes_the_rendering_agent_and_turn_timezone(monkeypatch):
    from agentflow_core.execution.runtime_context import RuntimeContext
    from agentflow_core.prompts.block_registry import PromptBlockRegistration, PromptContext, prompt_block_registry
    from agentflow_core.prompts.company_context_deltas import append_company_context_update

    async def render(ctx: PromptContext) -> str:
        return f"{ctx.agent_name} in {ctx.user_timezone}"

    registration = PromptBlockRegistration(name="company_context", builder=render)
    monkeypatch.setitem(prompt_block_registry._blocks, registration.name, registration)
    context = RuntimeContext(memory_enabled=False, user_timezone="Europe/Paris")
    await append_company_context_update(context, "older-profile", agent_name="SupportAgent", timeout=1)
    assert "SupportAgent in Europe/Paris" in context.user_prompt_reminder_blocks[0]
