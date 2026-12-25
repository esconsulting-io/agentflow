"""Context-loading degradation warnings for the agent chat surface.

Covers the two surfaces a silent enrichment failure must reach: the
``<context_loading_warnings>`` block injected into the model's turn input,
and the ``context_warnings`` payload returned to the client. The agent's own
configured KBs degrade just as silently as an explicit ``knowledge_bases``
selection, so both must warn regardless of how the KBs were selected.
"""

from types import SimpleNamespace

import pytest

from agentflow_core.app.endpoints import chat_preparation as exec_mod
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.utils.prompt_errors import PromptBlockContractError


def test_system_prompt_degradation_warnings_render():
    """Prompt-block degradation reaches the model and client payload."""
    blocks_warning = exec_mod.ContextLoadingWarning(
        source="system_prompt",
        code="prompt_blocks_degraded",
        message="Part of the agent's configured system prompt could not be loaded for this turn.",
    )
    block = exec_mod.context_loading_warning_block([blocks_warning])
    assert "system_prompt (prompt_blocks_degraded)" in block
    assert blocks_warning.as_payload()["code"] == "prompt_blocks_degraded"


async def test_with_timeout_tracked_reports_timeout_degradation():
    async def _ok():
        return {"a": 1}

    async def _slow():
        import asyncio

        await asyncio.Event().wait()  # Never finishes; the timeout cancels it.

    ok = await exec_mod._with_timeout_tracked(_ok(), 1.0, {}, "ok")
    assert ok.value == {"a": 1}
    assert ok.degraded is False

    timed_out = await exec_mod._with_timeout_tracked(_slow(), 0.01, {}, "slow")
    assert timed_out.value == {}
    assert timed_out.degraded is True


async def test_with_timeout_tracked_propagates_non_timeout_failures():
    """A hard failure of a pre-LLM gather task fails the turn loudly rather than
    silently degrading — matching ``_with_timeout``."""

    async def _raise():
        raise RuntimeError("load failed")

    with pytest.raises(RuntimeError, match="load failed"):
        await exec_mod._with_timeout_tracked(_raise(), 1.0, {}, "raise")


async def test_with_required_timeout_raises_http_504():
    async def _slow():
        import asyncio

        await asyncio.Event().wait()  # Never finishes; the timeout cancels it.

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        await exec_mod._with_required_timeout(_slow(), 0.01, "prompt_configs")

    assert exc_info.value.status_code == 504
    assert "prompt_configs" in exc_info.value.detail


async def test_prompt_block_contract_error_does_not_degrade(monkeypatch):
    async def _raise_contract_error(*_args, **_kwargs):
        raise PromptBlockContractError("block_ids must be a list")

    monkeypatch.setattr(exec_mod, "build_registered_prompt_blocks", _raise_contract_error)

    agent = SimpleNamespace(name="PromptAgent", role=ExecutionType.AGENT, _db_agent_id="agent-db-id")
    with pytest.raises(ValueError, match="block_ids must be a list"):
        await exec_mod._build_prompt_block_sources_for_agent(
            agent,
            prompt_configs={"agent-db-id": {"block_ids": None}},
            preload_only=False,
            label="prompt_blocks",
            db_prompt_blocks=[],
        )


async def test_prompt_block_builder_value_error_degrades(monkeypatch):
    async def _raise_builder_error(*_args, **_kwargs):
        raise ValueError("builder failed")

    monkeypatch.setattr(exec_mod, "build_registered_prompt_blocks", _raise_builder_error)

    agent = SimpleNamespace(name="PromptAgent", role=ExecutionType.AGENT, _db_agent_id="agent-db-id")
    snapshot, rows = await exec_mod._build_prompt_block_sources_for_agent(
        agent,
        prompt_configs={"agent-db-id": {"block_ids": ["tenant_context"]}},
        preload_only=False,
        label="prompt_blocks",
        db_prompt_blocks=[],
    )

    assert snapshot is None
    assert rows == []


async def test_prompt_block_build_binds_fixture_catalog_scope(monkeypatch):
    from agentflow_core.evals.context import active_prompt_eval_environment

    async def _capture_eval_environment_scope(*_args, **_kwargs):
        assert active_prompt_eval_environment() == "generic"
        return {"available_knowledge_bases": "fixture catalog"}, []

    monkeypatch.setattr(exec_mod, "build_registered_prompt_blocks", _capture_eval_environment_scope)
    agent = SimpleNamespace(name="PromptAgent", role=ExecutionType.AGENT, _db_agent_id="agent-db-id")

    snapshot, _rows = await exec_mod._build_prompt_block_sources_for_agent(
        agent,
        prompt_configs={},
        preload_only=False,
        label="prompt_blocks",
        db_prompt_blocks=[],
        eval_environment="generic",
    )

    assert snapshot == {"available_knowledge_bases": "fixture catalog"}
