"""Background warming of sub-agent prompt blocks.

A sub-agent cannot reuse the root agent's prepared blocks — ``for_child_agent``
strips them because a sub-agent has its own assigned set — and nothing builds a
context snapshot keyed for one. The first delegated call therefore builds its
blocks inline, serially, inside the tool-call loop; cold, that build is slow
enough that ``prepare_request_context`` already guards it with a two-second
timeout.

These cover the ways the warming can silently stop paying for itself:
warming the wrong agents, building blocks that are not safe to precompute, and
one broken sub-agent taking its siblings down with it.
"""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from agentflow_core.app.endpoints import chat_preparation as prep_mod
from agentflow_core.evals.context import evaluation_prompt_active
from agentflow_core.utils.prompt_errors import PromptBlockContractError


def _agent(name: str, *, sub_agent_ids: list[str] | None = None) -> Any:
    sub_agents = {
        sub_agent_id: SimpleNamespace(name=f"Sub{index}", role="sub_agent", _db_agent_id=sub_agent_id)
        for index, sub_agent_id in enumerate(sub_agent_ids or [])
    }

    async def _get_sub_agent(sub_agent_id: str) -> Any:
        return sub_agents[sub_agent_id]

    return SimpleNamespace(
        name=name,
        _db_agent_id=f"{name}-db-id",
        list_sub_agent_ids=lambda: list(sub_agents),
        get_sub_agent=_get_sub_agent,
    )


async def test_bounds_concurrent_sub_agent_warmup(monkeypatch):
    """Warming many children must not exhaust the tenant's remote-I/O capacity."""
    active = 0
    peak = 0

    async def _fake_build(agent_name, **_kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            return {}, []
        finally:
            active -= 1

    monkeypatch.setattr(prep_mod, "build_registered_prompt_blocks", _fake_build)

    await prep_mod._warm_sub_agent_prompt_blocks(
        _agent("MainAgent", sub_agent_ids=[f"sub-{index}" for index in range(6)]),
        [],
        eval_environment=None,
    )

    assert peak <= 5


async def test_bounds_concurrent_sub_agent_loading():
    """Loading the child agents that feed warmup must use the same bound."""
    active = 0
    peak = 0
    sub_agent_ids = [f"sub-{index}" for index in range(6)]

    async def _get_sub_agent(sub_agent_id: str) -> Any:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            return SimpleNamespace(name=sub_agent_id, _db_agent_id=sub_agent_id)
        finally:
            active -= 1

    parent_agent = SimpleNamespace(
        list_sub_agent_ids=lambda: sub_agent_ids,
        get_sub_agent=_get_sub_agent,
    )

    loaded = await prep_mod._load_child_sub_agents(parent_agent)

    assert [sub_agent_id for sub_agent_id, _sub_agent in loaded] == sub_agent_ids
    assert peak <= 5


@pytest.mark.parametrize("is_evaluation", [False, True])
async def test_warms_every_sub_agent_with_only_the_preloadable_blocks(monkeypatch, is_evaluation):
    """Warming must target the sub-agents, and must not build non-preloadable blocks.

    ``preload_only`` is what restricts the build to blocks that are safe to
    cache ahead of the request. Dropping it would run real-time and per-user
    builders in the background for a sub-agent that may never be invoked.
    """
    built: list[tuple[str, bool, Any, bool]] = []
    request_rows: list[Any] = []

    async def _fake_build(agent_name, *, preload_only, db_prompt_blocks, **_kwargs):
        built.append((agent_name, preload_only, db_prompt_blocks, evaluation_prompt_active()))
        return {}, []

    monkeypatch.setattr(prep_mod, "build_registered_prompt_blocks", _fake_build)

    await prep_mod._warm_sub_agent_prompt_blocks(
        _agent("MainAgent", sub_agent_ids=["sub-a", "sub-b"]),
        request_rows,
        eval_environment=None,
        is_evaluation=is_evaluation,
    )

    assert sorted(name for name, _, _, _ in built) == ["Sub0", "Sub1"]
    assert all(preload_only is True for _, preload_only, _, _ in built)
    # The rows the request already loaded are reused, not re-queried per sub-agent.
    assert all(rows is request_rows for _, _, rows, _ in built)
    assert all(evaluation is is_evaluation for _, _, _, evaluation in built)
    assert "MainAgent" not in [name for name, _, _, _ in built]


async def test_one_broken_sub_agent_does_not_stop_its_siblings(monkeypatch):
    """A sub-agent with a broken prompt-block contract must not un-warm the rest.

    The per-agent block build re-raises prompt-block contract errors rather
    than degrading, so without ``return_exceptions`` the first failure would
    abort the gather and leave the siblings' builds orphaned.
    """
    warmed: list[str] = []

    async def _fake_build(agent_name, **_kwargs):
        if agent_name == "Sub0":
            raise PromptBlockContractError("prompt block contract violated")
        warmed.append(agent_name)
        return {}, []

    monkeypatch.setattr(prep_mod, "build_registered_prompt_blocks", _fake_build)

    await prep_mod._warm_sub_agent_prompt_blocks(
        _agent("MainAgent", sub_agent_ids=["sub-a", "sub-b", "sub-c"]),
        [],
        eval_environment=None,
    )

    assert sorted(warmed) == ["Sub1", "Sub2"]


async def test_reports_broken_sub_agent_without_stopping_its_siblings(monkeypatch):
    warnings: list[dict] = []

    async def _fake_build(agent_name, **_kwargs):
        if agent_name == "Sub0":
            raise PromptBlockContractError("prompt block contract violated")
        return {}, []

    monkeypatch.setattr(prep_mod, "build_registered_prompt_blocks", _fake_build)

    def warning(message, *, event, data):
        warnings.append({"message": message, "event": event, "data": data})

    monkeypatch.setattr(prep_mod.logger, "warning", warning)

    await prep_mod._warm_sub_agent_prompt_blocks(
        _agent("MainAgent", sub_agent_ids=["sub-a", "sub-b"]),
        [],
        eval_environment=None,
    )

    assert warnings == [
        {
            "message": "Could not warm prompt blocks for sub-agent 'sub-a': prompt block contract violated",
            "event": "chat.prompt_preload.sub_agent_warm_failed",
            "data": {"sub_agent_id": "sub-a", "error": "prompt block contract violated"},
        }
    ]
