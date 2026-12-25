"""Native provider compaction through the real agent, LiteLLM and accounting stack, with only provider HTTP stubbed."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import copy
import json
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from aiohttp import web
import pytest
import sqlalchemy as sa

from agentflow_core.agents import conversation_memory
from agentflow_core.agents.conversation_memory import ConversationMemoryManager
from agentflow_core.agents.memory_checkpoint import SummaryRequest
from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.history_rebuilder import rebuild
from agentflow_core.database.connection import get_async_session, tenant_context
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.database.migration_models import Agent, Conversation, ConversationPart
from agentflow_core.llm.http_client import close_shared_http_client
from agentflow_core.llm.memory_config import MemoryConfig
from agentflow_core.llm.model_registry import get_model_spec
from tests.fixtures.principals import set_full_context_fixture
from tests.integration.test_responses_store_gate import (
    _errors,
    _message_item,
    _prepare_tenant,
    _run_turn,
    _ScriptedResponse,
)

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]


@pytest.fixture(autouse=True)
async def _fresh_provider_pool():
    """Each test's event loop gets its own provider connection pool."""
    yield
    await close_shared_http_client()


_FILLER = "The supplier review covered pricing, delivery windows and contract terms in detail. " * 60


def _compaction_item(model: str) -> dict[str, Any]:
    return {"type": "compaction", "id": f"cmp_{uuid4().hex}", "encrypted_content": f"enc-{model}-{uuid4().hex}"}


@asynccontextmanager
async def _provider(
    responses: list[_ScriptedResponse], compaction: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[dict[str, list[dict[str, Any]]]]:
    """Serve scripted ``/v1/responses`` streams and one ``/v1/responses/compact`` result; record every body."""
    requests: dict[str, list[dict[str, Any]]] = {"responses": [], "compact": []}
    scripted = list(responses)

    async def respond(request: web.Request) -> web.StreamResponse:
        body = await request.json()
        requests["responses"].append(body)
        stream = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await stream.prepare(request)
        await scripted.pop(0).write(stream, body["model"])
        return stream

    async def compact(request: web.Request) -> web.Response:
        body = await request.json()
        requests["compact"].append(body)
        return web.json_response(
            {
                "id": f"resp_compact_{uuid4().hex}",
                "object": "response.compaction",
                "created_at": 1_790_000_000,
                "output": [
                    {
                        "type": "message",
                        "id": f"msg_{uuid4().hex}",
                        "role": "user",
                        "status": "completed",
                        "content": [{"type": "input_text", "text": "Plan the supplier review."}],
                    },
                    compaction,
                ],
                "usage": {
                    "input_tokens": 6_000,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens": 40,
                    "output_tokens_details": {"reasoning_tokens": 0},
                    "total_tokens": 6_040,
                },
            }
        )

    app = web.Application()
    app.router.add_post("/v1/responses", respond)
    app.router.add_post("/v1/responses/compact", compact)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{port}/v1")
    monkeypatch.setenv("XAI_API_BASE", f"http://127.0.0.1:{port}/v1")
    try:
        yield requests
        assert scripted == [], "the agent sent fewer provider requests than scripted"
    finally:
        await runner.cleanup()


def _long_history() -> list[dict[str, Any]]:
    history: list[dict[str, Any]] = []
    for index in range(6):
        history.append({"role": "user", "content": f"Review supplier {index}. {_FILLER}"})
        history.append({"role": "assistant", "content": f"Supplier {index} reviewed. {_FILLER}"})
    return history


async def _run_bound_turn(**kwargs: Any) -> tuple[list, Any]:
    """Run ``_run_turn``, which clears the request context, and keep the test's tenant bound afterwards."""
    async with tenant_context(kwargs["processing_tenant"]):
        return await _run_turn(**kwargs)


async def _compact_usage_events() -> list[Any]:
    async with get_async_session() as session:
        return list(
            (
                await session.execute(
                    sa.text(
                        "SELECT model_name, total_cost_usd, pricing_basis FROM llm_usage_events "
                        "WHERE metadata->>'operation' = 'responses_compact' ORDER BY created_at"
                    )
                )
            ).all()
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["openai/gpt-5.4-mini", "xai/grok-4.7"])
async def test_native_model_compacts_once_and_resends_the_item_verbatim(
    model, processing_tenant, funded_processing_tenant, monkeypatch
):
    """Crossing the budget calls the billed compact endpoint once; every later request carries its item unchanged.

    The compact response carries no provider cost receipt (xAI sends no ``cost_in_usd_ticks`` for it), so the
    operation settles from the model's published catalog token prices for every provider.
    """
    await _prepare_tenant(processing_tenant, model, monkeypatch)
    monkeypatch.setattr("agentflow_core.llm.memory_config.get_model_context_window", lambda _model: 9_000)
    compaction = _compaction_item(model)
    events_before = await _compact_usage_events()

    first_turn = [_ScriptedResponse("resp_1", [_message_item("Supplier 3 is cheapest.")])]
    async with _provider(first_turn, compaction, monkeypatch) as requests:
        events, context = await _run_bound_turn(
            model=model,
            user_input="Which supplier is cheapest?",
            prior_history=_long_history(),
            custom_metrics={},
            processing_tenant=processing_tenant,
            funded_processing_tenant=funded_processing_tenant,
            monkeypatch=monkeypatch,
        )
        assert [event.content for event in _errors(events)] == []
    [compact_request] = requests["compact"]
    assert compact_request["model"] == model.split("/", 1)[1]
    assert "Review supplier 0." in json.dumps(compact_request["input"])
    assert "store" not in compact_request and "reasoning" not in compact_request
    [compacted] = requests["responses"]
    assert compaction in compacted["input"]
    assert "Review supplier 0." not in json.dumps(compacted["input"])
    [settled] = (await _compact_usage_events())[len(events_before) :]
    prices = get_model_spec(model).cost_per_1k_tokens
    assert settled.model_name == model
    assert settled.total_cost_usd == (6_000 * prices["input"] + 40 * prices["output"]) / 1_000
    assert settled.pricing_basis["pricing_source"] == "provider_rate_card"

    second_turn = [_ScriptedResponse("resp_2", [_message_item("Supplier 4 is second.")])]
    async with _provider(second_turn, _compaction_item(model), monkeypatch) as requests:
        events, _context = await _run_bound_turn(
            model=model,
            user_input="And second cheapest?",
            prior_history=[message for message in context.conversation_history if message["role"] != "system"],
            custom_metrics={},
            processing_tenant=processing_tenant,
            funded_processing_tenant=funded_processing_tenant,
            monkeypatch=monkeypatch,
        )
        assert [event.content for event in _errors(events)] == []
    assert requests["compact"] == [], "the stored compaction fits; the next turn must not compact again"
    [next_request] = requests["responses"]
    replayed = [item for item in next_request["input"] if item.get("type") == "compaction"]
    # The same JSON value the provider returned: every field and value, unchanged.
    assert replayed == [compaction]


class _CompactingService:
    """The provider's compaction result, at the service boundary, for the root checkpoint commit rule."""

    def __init__(self) -> None:
        self.calls = 0

    async def create_response(self, *, model, response_metadata, compact, **_kwargs):
        assert compact is True
        self.calls += 1
        response_metadata["compaction_output"] = {"items": [_compaction_item(model)], "output_tokens": 40}
        response_metadata["_reasoning_provenance"] = {"model": model, "account": None, "tools_digest": "d"}
        return SimpleNamespace()


@pytest.mark.asyncio
@pytest.mark.parametrize("digest_matches", [True, False])
async def test_root_checkpoint_commits_a_native_compaction_only_for_the_history_it_compacted(
    digest_matches, processing_tenant, monkeypatch
):
    """The commit re-derives the compacted history's digest; a different one is ``source_unverifiable``."""
    agent_id = f"native_checkpoint_agent_{uuid4().hex}"
    principal = set_full_context_fixture(None, processing_tenant, "native-checkpoint-owner", agent_id=agent_id)
    if not digest_matches:
        real_digest = conversation_memory.compaction_request_digest
        calls = {"count": 0}

        def digest(messages):
            calls["count"] += 1
            # The request records a digest of something other than the history it sent.
            return "0" * 64 if calls["count"] == 1 else real_digest(messages)

        monkeypatch.setattr(conversation_memory, "compaction_request_digest", digest)
    conversation_id = None
    try:
        async with get_async_session() as session, session.begin():
            session.add(Agent(id=agent_id, name=agent_id, created_by_user_id=principal.user_id, is_system_agent=False))
        conversation = await ConversationService.create_conversation(
            owner_user_id=principal.user_id, agent_id=agent_id, title="native checkpoint"
        )
        conversation_id = conversation.id
        covered_id = f"covered_{uuid4().hex}"
        async with get_async_session() as session, session.begin():
            session.add_all(
                [
                    ConversationPart(
                        id=covered_id,
                        conversation_id=conversation_id,
                        part_type="user",
                        seq=1,
                        content="covered source",
                        extra_metadata={},
                    ),
                    ConversationPart(
                        id=f"tail_{uuid4().hex}",
                        conversation_id=conversation_id,
                        part_type="user",
                        seq=2,
                        content="retained tail",
                        extra_metadata={},
                    ),
                ]
            )
            await session.execute(
                sa.update(Conversation).where(Conversation.id == conversation_id).values(next_conversation_part_seq=3)
            )
        root = f"native_root_{uuid4().hex}"
        manager = ConversationMemoryManager(config=MemoryConfig(keep_messages=1), llm_service=_CompactingService())
        async with standalone_conversation_writer(
            conversation_id=conversation_id,
            call_id=root,
            parent_call_id=None,
            user_id=principal.user_id,
            message_id=covered_id,
            agent_id=agent_id,
        ) as run:
            assert run is not None and current_root_turn() is not None
            with bind_response_root(root):
                history = await rebuild(conversation_id)
                compaction = manager.compact_history(
                    copy.deepcopy(history),
                    request=SummaryRequest(model="openai/gpt-5.4"),
                    conversation_id=conversation_id,
                    persist_checkpoint=True,
                    checkpoint_scope_key=None,
                    root_call_id=root,
                    trigger_reason="test",
                )
                if digest_matches:
                    compacted = await asyncio.wait_for(compaction, 15)
                    assert compacted[0]["native_compaction"]["items"][0]["type"] == "compaction"
                else:
                    with pytest.raises(RuntimeError, match="source_unverifiable"):
                        await asyncio.wait_for(compaction, 15)
        async with get_async_session() as session:
            checkpoint = await session.scalar(
                sa.text("SELECT extra_metadata->'llm_memory_checkpoint' FROM conversations WHERE id=:id"),
                {"id": conversation_id},
            )
        if digest_matches:
            assert checkpoint["native_compaction"]["items"][0]["type"] == "compaction"
            assert checkpoint["native_compaction"]["billed_tokens"] == 40
        else:
            assert checkpoint is None
    finally:
        try:
            async with get_async_session() as session, session.begin():
                if conversation_id is not None:
                    await session.execute(sa.delete(Conversation).where(Conversation.id == conversation_id))
                await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
        finally:
            clear_context()
