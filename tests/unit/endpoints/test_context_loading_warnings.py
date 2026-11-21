"""Context-loading degradation warnings for the agent chat surface.

Covers the two surfaces a silent enrichment failure must reach: the
``<context_loading_warnings>`` block injected into the model's turn input,
and the ``context_warnings`` payload returned to the client. The agent's own
configured KBs degrade just as silently as an explicit ``knowledge_bases``
selection, so both must warn regardless of how the KBs were selected.
"""

from types import SimpleNamespace
from typing import Any

import pytest

from app.endpoints import chat_preparation as exec_mod
from framework.models.enums import ExecutionType
from framework.models.kb_retrieval_options import KBRetrievalOptions, resolve_agent_retrieval_options
from framework.prompts.errors import PromptBlockContractError

pytestmark = pytest.mark.unit

_OPTIONS = resolve_agent_retrieval_options(KBRetrievalOptions(), None)


def _request(*, knowledge_bases: list[str] | None) -> Any:
    return SimpleNamespace(
        message="what is the policy?",
        knowledge_bases=knowledge_bases,
        retrieval_options=None,
        enable_query_rewrite=False,
        model=None,
    )


@pytest.mark.asyncio
async def test_agent_default_kb_search_failure_warns(monkeypatch):
    """A KB search failure warns even when the KBs were the agent's own defaults
    (``request.knowledge_bases is None``), not an explicit per-call selection."""

    async def _boom(**kwargs):  # noqa: ANN003, ARG001
        raise RuntimeError("vector db down")

    monkeypatch.setattr(exec_mod, "automatic_knowledge_search", _boom)

    outcome = await exec_mod.search_knowledge_bases_best_effort(
        ["kb-default"],
        message="what is the policy?",
        model=None,
        retrieval_options=_OPTIONS,
        conversation_history_for_rewrite=None,
        failure_label="Knowledge base search",
    )

    assert outcome.results is None
    assert len(outcome.warnings) == 1
    warning = outcome.warnings[0]
    assert warning.source == "knowledge_bases"
    assert warning.code == "search_failed"
    assert warning.requested_count == 1


@pytest.mark.asyncio
async def test_kb_search_http_exception_still_surfaces(monkeypatch):
    """User-facing KB HTTP errors are not swallowed into a warning."""
    from fastapi import HTTPException

    async def _search_conflict(**kwargs):  # noqa: ANN003, ARG001
        raise HTTPException(status_code=409, detail="search conflict")

    monkeypatch.setattr(exec_mod, "automatic_knowledge_search", _search_conflict)

    with pytest.raises(HTTPException) as exc_info:
        await exec_mod.search_knowledge_bases_best_effort(
            ["kb-default"],
            message="what is the policy?",
            model=None,
            retrieval_options=_OPTIONS,
            conversation_history_for_rewrite=None,
            failure_label="Knowledge base search",
        )
    assert exc_info.value.status_code == 409


def test_kb_timeout_warning_reaches_model_block_and_client_payload():
    """A KB timeout warning renders into both the model-facing block and the
    machine-readable client payload."""
    warning = exec_mod._context_loading_timeout_warning("knowledge_bases", requested_count=2)

    block = exec_mod.context_loading_warning_block([warning])
    assert block is not None
    assert "<context_loading_warnings>" in block
    assert "knowledge_bases (search_timeout)" in block

    payload = warning.as_payload()
    assert payload == {
        "source": "knowledge_bases",
        "code": "search_timeout",
        "message": warning.message,
        "requested_count": 2,
    }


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


@pytest.mark.asyncio
async def test_with_timeout_tracked_reports_timeout_degradation():
    async def _ok():
        return {"a": 1}

    async def _slow():
        import asyncio

        await asyncio.sleep(1)

    ok = await exec_mod._with_timeout_tracked(_ok(), 1.0, {}, "ok")
    assert ok.value == {"a": 1}
    assert ok.degraded is False

    timed_out = await exec_mod._with_timeout_tracked(_slow(), 0.01, {}, "slow")
    assert timed_out.value == {}
    assert timed_out.degraded is True


@pytest.mark.asyncio
async def test_with_timeout_tracked_propagates_non_timeout_failures():
    """A hard failure of a pre-LLM gather task fails the turn loudly rather than
    silently degrading — matching ``_with_timeout``."""

    async def _raise():
        raise RuntimeError("load failed")

    with pytest.raises(RuntimeError, match="load failed"):
        await exec_mod._with_timeout_tracked(_raise(), 1.0, {}, "raise")


@pytest.mark.asyncio
async def test_with_required_timeout_raises_http_504():
    async def _slow():
        import asyncio

        await asyncio.sleep(1)

    with pytest.raises(exec_mod.HTTPException) as exc_info:
        await exec_mod._with_required_timeout(_slow(), 0.01, "prompt_configs")

    assert exc_info.value.status_code == 504
    assert "prompt_configs" in exc_info.value.detail


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_prompt_block_build_binds_fixture_catalog_scope(monkeypatch):
    from framework.evals.context import active_prompt_eval_environment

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
