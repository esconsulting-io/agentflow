"""Uploaded images stay visible in later turns, inside the cached prompt prefix, until compaction drops their turn.

The image is uploaded through the real attachments route into the session tenant database, the turn is persisted
with the production turn input, and later requests are rebuilt from stored history. S3 is served in memory at the
botocore boundary; the vision description, the summarizer and the caption call are stubbed at their provider calls.
Everything between runs as in production.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator, Callable, Iterator
import copy
from datetime import datetime, timezone
import hashlib
import io
import json
import os
import random
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from botocore.exceptions import ClientError
from httpx import ASGITransport, AsyncClient
from PIL import Image, ImageDraw
import pytest
from sqlalchemy import text

from app.asgi import app
from app.endpoints import chat_preparation, shared as shared_endpoint
from app.endpoints.agent_lab_session_state import AgentLabCandidate, _create_agent_lab_candidate_conversation
from app.endpoints.attachment_access import gather_authorized_attachment_contents
from app.endpoints.shared import BaseAgentRequest
from app.middleware.auth0_middleware import get_current_user
from framework import file_views, request_capture
from framework.agents._models import RuntimeContextInvariants
from framework.agents.agent import Agent
from framework.agents.conversation_memory import ConversationMemoryManager
from framework.agents.memory_checkpoint import MemoryCheckpoint, SummaryRequest, conversation_summary_message
from framework.attachments.ingestion import get_attachment_metadata
from framework.bootstrap.database_registry import DatabaseBackedRegistry
from framework.catalog_authoring.agent_catalog_store import AgentCatalogStore
from framework.context.attached_document import attached_document
from framework.context.tool_context import clear_context
from framework.context.turn_input import build_turn_input_artifact
from framework.context_aggregation import build_llm_input_with_context_tags
from framework.conversation_management.conversation_service import ConversationService
from framework.conversations import history_rebuilder
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.database.migration_models import ConversationPart
from framework.execution.root_turn import hold_root_turn
from framework.execution.root_turn_authority import bind_root_turn
from framework.execution.runtime_context import RuntimeContext
from framework.file_inputs import attachment_images
from framework.file_inputs.attachment_images import resolve_attachment_images
from framework.file_inputs.user_content import build_user_content
from framework.file_views import _unsupported
from framework.image_formats import PROVIDER_IMAGE_BUDGETS, VISION_FILE_TYPES
from framework.knowledge.automatic_search import AutomaticKnowledgeSearch
from framework.knowledge.kb_retrieval_options import KBRetrievalOptions, resolve_agent_retrieval_options
from framework.llm._prompt_cache import _apply_anthropic_history_cache, resolve_anthropic_cache_ttls
from framework.llm.memory_config import MemoryConfig
from framework.llm.model_registry import (
    get_model_provider,
    get_model_spec,
    get_supported_model_ids,
    supports_vision,
    validate_model_specs,
)
from framework.llm.tenant_resolution import resolve_vision_model
from framework.model_requests.message_seq import strip_seq_keys
from framework.models.agent_models import AgentConfig
from framework.models.executable import ExecutionContext
from framework.request_capture import record_llm_request_snapshot
from framework.request_snapshots.llm_request_snapshot_service import get_request_snapshot
from framework.storage.s3_service import get_s3_service
from framework.utils.async_tasks import drain_background_tasks
from framework.utils.service_registry import ServiceRegistry
from framework.vision.analyzer import VisionAnalyzer
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tests.integration.tools.kb_files_world import (
    in_memory_s3,
    isolated_provider_environment,
    run_tool,
    tool_result,
)
from tools.attachments.view_file import view_file

pytestmark = [pytest.mark.integration, pytest.mark.database]

_CLAUDE = "anthropic/claude-sonnet-4-5-20250929"
_VISION_MODEL = "openai/gpt-5.4"
_TEXT_ONLY_MODEL = "openai/gpt-4"
_TEXT_ONLY_CHAT_MODEL = "xai/grok-4.20"
_BEDROCK_CLAUDE = "bedrock/anthropic.claude-sonnet-5-5"
_ADMIN_SUBJECT = "dev|local-dev-user"
_USER_ID = canonical_test_user_id(_ADMIN_SUBJECT)


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), (200, 30, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


def _data_url(image: bytes) -> str:
    return f"data:image/png;base64,{base64.b64encode(image).decode('ascii')}"


@pytest.fixture
def provider_boundary(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    async def _describe(self, image_bytes: bytes, prompt: str, mime_type: str = "image/png", **_kwargs) -> str:
        return "A red rectangle."

    monkeypatch.setattr(VisionAnalyzer, "analyze_image_from_bytes", _describe)
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={_VISION_MODEL, _CLAUDE}), tenant_id=os.environ["TENANT"]
    )
    environment = isolated_provider_environment()
    next(environment)
    with in_memory_s3(os.environ["TENANT"]):
        yield
    next(environment, None)


@pytest.fixture
async def image_history_client(app_dependency_overrides, provider_boundary: None) -> AsyncIterator[AsyncClient]:
    tenant = os.environ["TENANT"]
    set_current_tenant(tenant)
    await close_database()
    app_dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=_USER_ID,
        email="local-dev-user@example.com",
        tenant_name=tenant,
        principal_type="user",
        token_scopes=[],
    )
    try:
        previous_registry = shared_endpoint.get_agent_registry()
    except RuntimeError:
        previous_registry = None
    shared_endpoint.set_agent_registry(DatabaseBackedRegistry())
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http_client:
            yield http_client
    finally:
        shared_endpoint.set_agent_registry(previous_registry)
        clear_context()
        await close_database()
        set_current_tenant(None)


@pytest.fixture
async def image_chat(image_history_client: AsyncClient) -> AsyncIterator[dict[str, str]]:
    agent_id = str(uuid4())
    await AgentCatalogStore(await get_database()).create_agent(
        AgentConfig(
            id=agent_id, name=f"ImageHistory{uuid4().hex}", description="Image history agent", is_system_agent=False
        )
    )
    conversation = await ConversationService.create_conversation(
        owner_user_id=_USER_ID, title="Image history", agent_id=agent_id
    )
    try:
        yield {"agent_id": agent_id, "conversation_id": conversation.id}
    finally:
        async with (await get_database()).async_session_factory() as session:
            await session.execute(text("DELETE FROM attachments WHERE conversation_id = :id"), {"id": conversation.id})
            await session.commit()
        await ConversationService.delete_conversation(conversation.id)
        async with (await get_database()).async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.commit()


class _ScriptedLLM:
    """An LLM service whose completion text comes from ``reply``, called with the request's messages."""

    def __init__(self, reply: Callable[[list[dict[str, Any]]], str]) -> None:
        self._reply = reply

    async def create_chat_completion(self, *, messages: list[dict[str, Any]], **_kwargs: Any) -> Any:
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=self._reply(messages)))])


def _serve_llm(monkeypatch: pytest.MonkeyPatch, service: _ScriptedLLM) -> None:
    """Make ``service`` the registered LLM service (what vision captions call) for this test."""
    monkeypatch.setitem(ServiceRegistry.all(), "llm_service", service)


def _bind_context(image_chat: dict[str, str]) -> None:
    set_full_context_fixture(
        bearer_token=None, tenant_id=os.environ["TENANT"], user_id=_USER_ID, agent_id=image_chat["agent_id"]
    )


async def _upload(
    image_history_client: AsyncClient, image_chat: dict[str, str], image: bytes, name: str = "chart.png"
) -> str:
    response = await image_history_client.post(
        f"/api/v1/agents/{image_chat['agent_id']}/attachments",
        data={"conversation_id": image_chat["conversation_id"]},
        files={"file": (name, image, "image/png")},
    )
    assert response.status_code == 200, response.text
    return response.json()["file_id"]


async def _attachment_contents(file_ids: list[str]) -> list[dict[str, Any]]:
    principal = authenticated_principal_fixture(
        user_id=_USER_ID, tenant_name=os.environ["TENANT"], principal_type="user", token_scopes=[]
    )
    return await gather_authorized_attachment_contents(file_ids, principal)


async def _user_turn(image_chat: dict[str, str], seq: int, message: str, file_ids: list[str] | None = None) -> str:
    """Persist one user turn the way chat preparation does; return the live enriched text the model received."""
    file_contents = await _attachment_contents(file_ids) if file_ids else []
    enriched = message
    enrichment_data = None
    if file_contents:
        packed = build_llm_input_with_context_tags(
            message=message, attachments=[attached_document(content) for content in file_contents]
        )
        enriched, enrichment_data = packed.llm_input, packed.enrichment_data
    await ConversationService.add_user_message_part(
        conversation_id=image_chat["conversation_id"],
        content=message,
        seq=seq,
        enrichment_data=enrichment_data,
        turn_input=build_turn_input_artifact(build_user_content(enriched, file_contents, "auto")),
        attachment_ids=file_ids,
    )
    return enriched


async def _assistant_turn(image_chat: dict[str, str], seq: int, reply: str) -> None:
    async with (await get_database()).async_session_factory() as session:
        session.add(
            ConversationPart(
                id=f"at_{uuid4().hex[:12]}",
                conversation_id=image_chat["conversation_id"],
                part_type="agent_text",
                seq=seq,
                started_at=datetime.now(timezone.utc).replace(tzinfo=None),
                content=reply,
            )
        )
        await session.commit()


async def _next_request(image_chat: dict[str, str], message: str, *, model: str) -> list[dict[str, Any]]:
    """Rebuild stored history, add the new user turn, and load images as the agent does before each model request."""
    history = strip_seq_keys(await history_rebuilder.rebuild(image_chat["conversation_id"]))
    messages = [{"role": "system", "content": "You are helpful."}, *history, {"role": "user", "content": message}]
    _bind_context(image_chat)
    return await resolve_attachment_images(messages, model=model)


def _image_parts(message: dict[str, Any]) -> list[dict[str, Any]]:
    content = message["content"]
    return [part for part in content if part["type"] == "image_url"] if isinstance(content, list) else []


def _texts(message: dict[str, Any]) -> str:
    content = message["content"]
    if isinstance(content, str):
        return content
    return "\n".join(part["text"] for part in content if part["type"] == "text")


async def test_a_follow_up_turn_resends_the_earlier_image_inside_the_cached_history(
    image_history_client: AsyncClient, image_chat: dict[str, str]
) -> None:
    """Fails when turn 2 gets a description instead of the image, or the image is outside the cached prefix."""
    image = _png()
    file_id = await _upload(image_history_client, image_chat, image)
    await _user_turn(image_chat, 1, "What is in this chart?", [file_id])
    await _assistant_turn(image_chat, 2, "A red chart.")

    stored = strip_seq_keys(await history_rebuilder.rebuild(image_chat["conversation_id"]))
    assert "data:image" not in json.dumps(stored)

    request = await _next_request(image_chat, "What color is it?", model=_CLAUDE)

    turn_one = request[1]
    assert turn_one["role"] == "user"
    assert _image_parts(turn_one) == [{"type": "image_url", "image_url": {"url": _data_url(image), "detail": "high"}}]
    assert "A red rectangle." not in _texts(turn_one)
    assert "view_file(source=<this attachment UUID>)" in _texts(turn_one)

    cached = _apply_anthropic_history_cache(request, _CLAUDE, ttls=resolve_anthropic_cache_ttls(_CLAUDE))
    [breakpoint_index] = [
        index
        for index, message in enumerate(cached)
        if isinstance(message["content"], list) and any("cache_control" in part for part in message["content"])
    ]
    assert cached[breakpoint_index]["role"] == "assistant"
    assert breakpoint_index > 1, "the image turn must sit inside the cached prefix"

    again = await _next_request(image_chat, "What color is it?", model=_CLAUDE)
    assert json.dumps(again) == json.dumps(request), "each replay must send identical bytes to keep the cache"


async def test_a_model_that_cannot_view_images_is_told_so_instead_of_getting_a_description(
    image_history_client: AsyncClient, image_chat: dict[str, str]
) -> None:
    file_id = await _upload(image_history_client, image_chat, _png())
    await _user_turn(image_chat, 1, "What is in this chart?", [file_id])
    await _assistant_turn(image_chat, 2, "A red chart.")

    request = await _next_request(image_chat, "And the title?", model=_TEXT_ONLY_MODEL)

    turn_one = request[1]
    assert _image_parts(turn_one) == []
    assert (
        f'Image "chart.png" (attachment {file_id}) is attached here, but the active model cannot view images'
        in _texts(turn_one)
    )
    assert "A red rectangle." not in _texts(turn_one)


async def test_a_deleted_image_becomes_an_explicit_unavailable_note(
    image_history_client: AsyncClient, image_chat: dict[str, str]
) -> None:
    file_id = await _upload(image_history_client, image_chat, _png())
    await _user_turn(image_chat, 1, "What is in this chart?", [file_id])
    await _assistant_turn(image_chat, 2, "A red chart.")
    async with (await get_database()).async_session_factory() as session:
        await session.execute(text("DELETE FROM attachments WHERE id = :id"), {"id": file_id})
        await session.commit()

    request = await _next_request(image_chat, "Again?", model=_CLAUDE)

    assert _image_parts(request[1]) == []
    assert f'Image "chart.png" (attachment {file_id}) was deleted, so it cannot be shown' in _texts(request[1])


async def test_after_compaction_drops_the_turn_the_summary_points_to_view_file_which_returns_the_pixels(
    image_history_client: AsyncClient, image_chat: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    image = _png()
    file_id = await _upload(image_history_client, image_chat, image)
    await _user_turn(image_chat, 1, "What is in this chart?", [file_id])
    await _assistant_turn(image_chat, 2, "A red chart.")
    await _user_turn(image_chat, 3, "Thanks.")
    await _assistant_turn(image_chat, 4, "You're welcome.")
    history = await history_rebuilder.rebuild(image_chat["conversation_id"])

    prompts: list[str] = []

    def _summarizer(messages: list[dict[str, Any]]) -> str:
        prompts.append(messages[-1]["content"])
        return "The user shared a chart and the assistant described it."

    manager = ConversationMemoryManager(MemoryConfig(keep_messages=2), llm_service=_ScriptedLLM(_summarizer))
    _bind_context(image_chat)
    compacted = await manager.compact_history(
        [{"role": "system", "content": "You are helpful."}, *history],
        request=SummaryRequest(model=_CLAUDE),
        conversation_id=image_chat["conversation_id"],
        persist_checkpoint=True,
        trigger_reason="test",
    )

    [prompt] = prompts
    assert f'[image "chart.png" (attachment {file_id})]' in prompt and "data:image" not in prompt
    checkpoint = MemoryCheckpoint.model_validate(
        await ConversationService.get_memory_checkpoint(image_chat["conversation_id"])
    )
    assert checkpoint.summary_text == "The user shared a chart and the assistant described it."
    assert [image.model_dump() for image in checkpoint.summarized_images] == [
        {"file_id": file_id, "filename": "chart.png"}
    ]
    summary = _texts(compacted[1])
    assert f'"chart.png": view_file(source={file_id})' in summary
    resolved = await resolve_attachment_images(strip_seq_keys(compacted), model=_CLAUDE)
    assert not any(_image_parts(message) for message in resolved)

    arguments = {"source": file_id}
    result = tool_result(
        await run_tool(
            view_file,
            {"previous_observations": "", **arguments},
            tenant=os.environ["TENANT"],
            user_id=_USER_ID,
            agent_id=image_chat["agent_id"],
            conversation_id=image_chat["conversation_id"],
        )
    )
    assert result["kind"] == "image"
    turn = [
        *strip_seq_keys(compacted),
        {"role": "user", "content": "Show me the chart again."},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "view",
                    "type": "function",
                    "function": {"name": "view_file", "arguments": json.dumps(arguments)},
                }
            ],
        },
        {"role": "tool", "name": "view_file", "tool_call_id": "view", "content": json.dumps(result)},
    ]
    _bind_context(image_chat)
    request = await file_views.append_view_images(turn, model=_CLAUDE, conversation_id=image_chat["conversation_id"])
    assert _image_parts(request[-1]) == [
        {"type": "image_url", "image_url": {"url": _data_url(image), "detail": "high"}}
    ]


async def test_a_stored_turn_that_said_read_attachment_for_an_image_now_points_to_view_file(
    image_history_client: AsyncClient, image_chat: dict[str, str]
) -> None:
    """Existing conversations keep rendering: a stored image turn without references replays with the new note."""
    file_id = await _upload(image_history_client, image_chat, _png())
    legacy_text = (
        f'What is this?\n<attached_document id="{file_id}" file="chart.png" type="file" status="deferred">'
        "Content was omitted from this turn because the remaining model context was insufficient. The original "
        "attachment is still available; read it with read_attachment(file_id=<this attachment UUID>), continuing "
        "from each page's Next start_line.</attached_document>"
    )
    await ConversationService.add_user_message_part(
        conversation_id=image_chat["conversation_id"],
        content="What is this?",
        seq=1,
        turn_input={"kind": "parts", "content": [{"type": "text", "text": legacy_text}]},
        attachment_ids=[file_id],
    )
    await _assistant_turn(image_chat, 2, "A chart.")

    request = await _next_request(image_chat, "Again?", model=_CLAUDE)

    turn_one = _texts(request[1])
    assert "read_attachment" not in turn_one
    assert "view it with view_file(source=<this attachment UUID>)" in turn_one
    assert _image_parts(request[1]) == []


async def _search_with_images(
    image_chat: dict[str, str], monkeypatch: pytest.MonkeyPatch, file_ids: list[str], model: str
) -> tuple[Any, list[str]]:
    queries: list[str] = []

    async def _search(*, kb_ids, query, options, conversation_history):
        queries.append(query)
        return AutomaticKnowledgeSearch({"results": [{"id": "r1"}], "total_results": 1, "search_metadata": {}}, ())

    monkeypatch.setattr(chat_preparation, "automatic_knowledge_search", _search)
    _bind_context(image_chat)
    outcome = await chat_preparation.search_knowledge_bases_best_effort(
        ["kb-1"],
        message="what does this show?",
        model=model,
        retrieval_options=resolve_agent_retrieval_options(KBRetrievalOptions(), None),
        conversation_history_for_rewrite=None,
        failure_label="KB search",
        image_contents=await _attachment_contents(file_ids),
    )
    return outcome, queries


async def test_a_caption_is_added_to_the_search_query(
    image_history_client: AsyncClient, image_chat: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    file_id = await _upload(image_history_client, image_chat, _png())
    seen: list[list[dict[str, Any]]] = []

    def _caption(messages: list[dict[str, Any]]) -> str:
        seen.append(messages[-1]["content"])
        return "a red rectangle"

    _serve_llm(monkeypatch, _ScriptedLLM(_caption))

    outcome, queries = await _search_with_images(image_chat, monkeypatch, [file_id], _VISION_MODEL)

    assert queries == ["what does this show?\n\n[image: a red rectangle]"]
    assert outcome.warnings == []
    assert [part["type"] for part in seen[0]] == ["text", "image_url"]


async def test_a_caption_failure_warns_and_still_searches_the_text(
    image_history_client: AsyncClient, image_chat: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    file_id = await _upload(image_history_client, image_chat, _png())

    def _provider_down(_messages: list[dict[str, Any]]) -> str:
        raise ConnectionError("vision provider unreachable")

    _serve_llm(monkeypatch, _ScriptedLLM(_provider_down))

    outcome, queries = await _search_with_images(image_chat, monkeypatch, [file_id], _VISION_MODEL)

    assert queries == ["what does this show?"]
    assert outcome.results == {"results": [{"id": "r1"}], "total_results": 1, "search_metadata": {}}
    [warning] = outcome.warnings
    assert (warning.source, warning.code) == ("knowledge_bases", "image_caption_failed")
    assert "the caption call failed (ConnectionError)" in warning.message
    assert "knowledge_bases (image_caption_failed)" in chat_preparation.context_loading_warning_block(outcome.warnings)


async def test_no_vision_model_for_the_caption_warns_and_still_searches_the_text(
    image_history_client: AsyncClient, image_chat: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    file_id = await _upload(image_history_client, image_chat, _png())
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={_TEXT_ONLY_MODEL}), tenant_id=os.environ["TENANT"]
    )

    outcome, queries = await _search_with_images(image_chat, monkeypatch, [file_id], _TEXT_ONLY_MODEL)

    assert queries == ["what does this show?"]
    [warning] = outcome.warnings
    assert warning.code == "image_caption_failed"
    assert "no vision-capable model is available" in warning.message


async def test_gif_is_not_advertised_or_accepted(image_history_client: AsyncClient, image_chat: dict[str, str]) -> None:
    assert ".gif" not in VISION_FILE_TYPES
    assert ".gif" not in view_file.get().description
    assert "(.jpeg, .jpg, .png, .webp)" in _unsupported("clip.gif").message

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (0, 0, 0)).save(buffer, format="GIF")
    response = await image_history_client.post(
        f"/api/v1/agents/{image_chat['agent_id']}/attachments",
        data={"conversation_id": image_chat["conversation_id"]},
        files={"file": ("clip.gif", buffer.getvalue(), "image/gif")},
    )
    assert response.status_code == 400
    assert ".gif" not in response.json()["detail"].split("Supported types:")[-1]


async def test_an_image_turn_replays_unchanged_as_later_turns_arrive(
    image_history_client: AsyncClient, image_chat: dict[str, str]
) -> None:
    """Fails when an older image turn is re-rendered on a later request instead of replaying as persisted."""
    image = _png()
    file_id = await _upload(image_history_client, image_chat, image)
    await _user_turn(image_chat, 1, "What is in this chart?", [file_id])
    await _assistant_turn(image_chat, 2, "A red chart.")
    await _user_turn(image_chat, 3, "Follow-up 3")
    await _assistant_turn(image_chat, 4, "Ok.")

    early = (await _next_request(image_chat, "Next?", model=_CLAUDE))[1]
    for seq in (5, 7):
        await _user_turn(image_chat, seq, f"Follow-up {seq}")
        await _assistant_turn(image_chat, seq + 1, "Ok.")
    late = (await _next_request(image_chat, "One more?", model=_CLAUDE))[1]

    assert late == early
    assert _image_parts(late) == [{"type": "image_url", "image_url": {"url": _data_url(image), "detail": "high"}}]


async def test_request_snapshot_names_the_attachment_and_verifies_the_image_turn(
    image_history_client: AsyncClient, image_chat: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a snapshot stores pixels, or an image turn's first dispatch is flagged as drift."""
    monkeypatch.setattr(request_capture, "LLM_REQUEST_SNAPSHOT_ENABLED", True)
    image = _png()
    file_id = await _upload(image_history_client, image_chat, image)
    live_text = await _user_turn(image_chat, 1, "What is in this chart?", [file_id])

    # The first dispatch of the turn: the rebuilt prefix plus the live input, whose attached-document body is still
    # inline (history defers it).
    [turn] = strip_seq_keys(await history_rebuilder.rebuild(image_chat["conversation_id"]))
    anchor, replayed_text, reference = turn["content"]
    assert reference["type"] == "attachment_image" and replayed_text["text"] != live_text
    live_turn = {**turn, "content": [anchor, {"type": "text", "text": live_text}, reference]}
    _bind_context(image_chat)
    sent = await resolve_attachment_images(
        [{"role": "system", "content": "You are helpful."}, live_turn], model=_CLAUDE
    )
    assert _image_parts(sent[1])
    call_id = f"call_{uuid4().hex[:12]}"
    usage_event_key = f"usage_{uuid4().hex[:12]}"

    run = await ConversationService.create_run(
        conversation_id=image_chat["conversation_id"], root_call_id=call_id, user_id=_USER_ID, message_id=None
    )
    async with hold_root_turn(
        tenant_id=os.environ["TENANT"], conversation_id=image_chat["conversation_id"], run_id=run.id
    ) as lease:
        with bind_root_turn(lease):
            assert await record_llm_request_snapshot(
                tenant_id=os.environ["TENANT"],
                context=SimpleNamespace(call_id=call_id, conversation_id=image_chat["conversation_id"]),
                usage_event_key=usage_event_key,
                messages=sent,
                tools=None,
                params={"model": _CLAUDE},
                provider_request={"model": _CLAUDE, "messages": sent},
            )
            await drain_background_tasks()
            await ConversationService.finalize_run(run.id, status="completed")

    snapshot = await get_request_snapshot(call_id)
    assert snapshot is not None
    assert snapshot.capture_reason == "verified"
    stored = json.dumps([snapshot.request_messages, snapshot.params])
    assert "data:image" not in stored and base64.b64encode(image).decode("ascii") not in stored
    assert snapshot.request_messages[1]["content"][2] == {
        "type": "attachment_image",
        "file_id": file_id,
        "filename": "chart.png",
        "detail": "auto",
    }
    assert snapshot.params["provider_request"]["messages"][1]["content"][2]["type"] == "attachment_image"
    async with (await get_database()).async_session_factory() as session:
        await session.execute(text("DELETE FROM llm_request_snapshots WHERE call_id = :id"), {"id": call_id})
        await session.commit()


async def _referencing_turn(conversation_id: str, seq: int, message: str, file_ids: list[str]) -> None:
    """A turn that reuses attachments linked to another conversation: persisted as references, not re-linked."""
    file_contents = await _attachment_contents(file_ids)
    packed = build_llm_input_with_context_tags(
        message=message, attachments=[attached_document(content) for content in file_contents]
    )
    await ConversationService.add_user_message_part(
        conversation_id=conversation_id,
        content=message,
        seq=seq,
        enrichment_data=packed.enrichment_data,
        turn_input=build_turn_input_artifact(build_user_content(packed.llm_input, file_contents, "auto")),
    )


async def _request_in(conversation_id: str, *, model: str) -> list[dict[str, Any]]:
    history = strip_seq_keys(await history_rebuilder.rebuild(conversation_id))
    return await resolve_attachment_images(
        [{"role": "system", "content": "You are helpful."}, *history, {"role": "user", "content": "Next?"}],
        model=model,
    )


async def test_an_image_reused_from_another_conversation_follows_the_attachment_read_rule(
    image_history_client: AsyncClient, image_chat: dict[str, str]
) -> None:
    """Fails when an image linked to another conversation the caller can read is dropped, or one it cannot is sent."""
    image = _png()
    file_id = await _upload(image_history_client, image_chat, image)
    other = await ConversationService.create_conversation(
        owner_user_id=_USER_ID, title="Reuse", agent_id=image_chat["agent_id"]
    )
    try:
        await _referencing_turn(other.id, 1, "Compare with this chart.", [file_id])
        _bind_context(image_chat)
        request = await _request_in(other.id, model=_CLAUDE)
        assert _image_parts(request[1]) == [
            {"type": "image_url", "image_url": {"url": _data_url(image), "detail": "high"}}
        ]

        set_full_context_fixture(
            bearer_token=None,
            tenant_id=os.environ["TENANT"],
            user_id=canonical_test_user_id("image-history-outsider"),
            agent_id=image_chat["agent_id"],
        )
        denied = await _request_in(other.id, model=_CLAUDE)
        assert _image_parts(denied[1]) == []
        assert "the current user cannot read this attachment" in _texts(denied[1])
    finally:
        await ConversationService.delete_conversation(other.id)


async def test_an_agent_lab_candidate_run_sees_the_seed_image(
    image_history_client: AsyncClient, image_chat: dict[str, str]
) -> None:
    """Fails when a Lab candidate conversation, which references the source turn's attachment, loses the image."""
    image = _png()
    file_id = await _upload(image_history_client, image_chat, image)
    await _user_turn(image_chat, 1, "What is in this chart?", [file_id])
    async with (await get_database()).async_session_factory() as session, session.begin():
        _, candidate_conversation = await _create_agent_lab_candidate_conversation(
            session=session,
            user_id=_USER_ID,
            title="Image seed",
            experiment_id=f"exp_{uuid4().hex[:12]}",
            candidate=AgentLabCandidate(
                id="candidate-1",
                kind="agent",
                agent_id=image_chat["agent_id"],
                name="ImageLab",
                display_name="Image",
                tool_count=0,
            ),
        )
    try:
        await _referencing_turn(candidate_conversation.id, 1, "What is in this chart?", [file_id])
        _bind_context(image_chat)
        request = await _request_in(candidate_conversation.id, model=_CLAUDE)
        assert _image_parts(request[1]) == [
            {"type": "image_url", "image_url": {"url": _data_url(image), "detail": "high"}}
        ]
    finally:
        await ConversationService.delete_conversation(candidate_conversation.id)


def _noise_png(width: int, height: int, seed: int) -> bytes:
    buffer = io.BytesIO()
    Image.frombytes("RGB", (width, height), random.Random(seed).randbytes(width * height * 3)).save(buffer, "PNG")
    return buffer.getvalue()


def _screenshot_png(index: int) -> bytes:
    image = Image.new("RGB", (2400, 1600), (245, 245, 245))
    draw = ImageDraw.Draw(image)
    draw.rectangle((100, 100 + index * 40, 2300, 160 + index * 40), fill=(30, 90, 200))
    draw.text((120, 1400), f"Screenshot {index}", fill=(0, 0, 0))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _decoded(part: dict[str, Any]) -> tuple[bytes, Image.Image]:
    data = base64.b64decode(part["image_url"]["url"].split(",", 1)[1])
    return data, Image.open(io.BytesIO(data))


async def test_a_large_image_and_many_screenshots_stay_within_provider_limits_on_every_later_turn(
    image_history_client: AsyncClient, image_chat: dict[str, str]
) -> None:
    """Fails when a replayed request would exceed a provider's per-image, dimension, count or byte limits."""
    large = _noise_png(1700, 1250, seed=7)
    assert len(large) > 5 * 1024 * 1024
    large_id = await _upload(image_history_client, image_chat, large, name="photo.png")
    await _user_turn(image_chat, 1, "Here is a photo.", [large_id])
    await _assistant_turn(image_chat, 2, "Got it.")
    screenshot_ids = [
        await _upload(image_history_client, image_chat, _screenshot_png(index), name=f"shot{index}.png")
        for index in range(22)
    ]
    await _user_turn(image_chat, 3, "And these screenshots.", screenshot_ids)
    await _assistant_turn(image_chat, 4, "Got them.")

    for seq in (5, 7):
        request = await _next_request(image_chat, "What changed?", model=_CLAUDE)
        parts = [part for message in request for part in _image_parts(message)]
        assert len(parts) == 23
        encoded = [len(part["image_url"]["url"]) for part in parts]
        assert max(encoded) <= 3_700_000 + len("data:image/jpeg;base64,")
        assert sum(encoded) <= PROVIDER_IMAGE_BUDGETS["anthropic"].max_encoded_bytes
        assert all(max(_decoded(part)[1].size) <= 1568 for part in parts)
        await _user_turn(image_chat, seq, "What changed?")
        await _assistant_turn(image_chat, seq + 1, "Nothing.")

    bedrock = await _next_request(image_chat, "Again?", model=_BEDROCK_CLAUDE)
    sent = [part for message in bedrock for part in _image_parts(message)]
    assert len(sent) == PROVIDER_IMAGE_BUDGETS["bedrock"].max_images
    notes = "\n".join(_texts(message) for message in bedrock if message["role"] == "user")
    assert f"view_file(source={large_id})" in notes
    assert "newer images already fill the model's per-request image limit" in notes


async def test_a_transient_storage_error_is_retried_once_then_reported_as_temporary(
    image_history_client: AsyncClient, image_chat: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    image = _png()
    file_id = await _upload(image_history_client, image_chat, image)
    await _user_turn(image_chat, 1, "What is in this chart?", [file_id])
    await _assistant_turn(image_chat, 2, "A red chart.")
    storage = type(get_s3_service(os.environ["TENANT"]))
    real_download = storage.download_file
    failures = {"left": 1}

    async def _flaky_download(self, *args: Any, **kwargs: Any) -> Any:
        if failures["left"] > 0:
            failures["left"] -= 1
            raise ClientError({"Error": {"Code": "SlowDown", "Message": "throttled"}}, "GetObject")
        return await real_download(self, *args, **kwargs)

    monkeypatch.setattr(storage, "download_file", _flaky_download)
    attachment_images._normalized_images.clear()
    request = await _next_request(image_chat, "Again?", model=_CLAUDE)
    assert _image_parts(request[1]) == [{"type": "image_url", "image_url": {"url": _data_url(image), "detail": "high"}}]

    failures["left"] = 2
    attachment_images._normalized_images.clear()
    unreachable = await _next_request(image_chat, "Again?", model=_CLAUDE)
    assert _image_parts(unreachable[1]) == []
    assert f'Image "chart.png" (attachment {file_id}) is temporarily unavailable' in _texts(unreachable[1])


async def test_a_row_without_a_checksum_records_it_on_first_load(
    image_history_client: AsyncClient, image_chat: dict[str, str]
) -> None:
    file_id = await _upload(image_history_client, image_chat, _png())
    await _user_turn(image_chat, 1, "What is in this chart?", [file_id])
    async with (await get_database()).async_session_factory() as session:
        await session.execute(
            text(
                "UPDATE attachments SET extra_metadata = (extra_metadata::jsonb - 'content_hash')::json WHERE id = :id"
            ),
            {"id": file_id},
        )
        await session.commit()
    assert (await get_attachment_metadata(file_id, tenant=os.environ["TENANT"]))["content_hash"] is None
    attachment_images._normalized_images.clear()

    request = await _next_request(image_chat, "Again?", model=_CLAUDE)

    assert _image_parts(request[1])
    recorded = (await get_attachment_metadata(file_id, tenant=os.environ["TENANT"]))["content_hash"]
    assert recorded == hashlib.sha256(_png()).hexdigest()


async def test_a_malformed_stored_reference_becomes_a_note_not_a_failed_request(image_chat: dict[str, str]) -> None:
    await ConversationService.add_user_message_part(
        conversation_id=image_chat["conversation_id"],
        content="Look",
        seq=1,
        turn_input={
            "kind": "parts",
            "content": [{"type": "text", "text": "Look"}, {"type": "attachment_image", "file_id": "not-a-uuid"}],
        },
    )
    _bind_context(image_chat)
    history = strip_seq_keys(await history_rebuilder.rebuild(image_chat["conversation_id"]))
    request = await resolve_attachment_images(history, model=_CLAUDE)
    assert "An image reference in this message is malformed" in _texts(request[0])


def _request(message: str, image_chat: dict[str, str]) -> BaseAgentRequest:
    return BaseAgentRequest(
        message=message,
        conversation_id=image_chat["conversation_id"],
        message_id=f"m_{uuid4().hex[:12]}",
        model=_TEXT_ONLY_CHAT_MODEL,
    )


async def test_a_follow_up_on_a_text_only_model_runs_on_a_vision_model_while_images_are_in_history(
    image_history_client: AsyncClient, image_chat: dict[str, str]
) -> None:
    file_id = await _upload(image_history_client, image_chat, _png())
    await _user_turn(image_chat, 1, "What is in this chart?", [file_id])
    await _assistant_turn(image_chat, 2, "A red chart.")
    history = strip_seq_keys(await history_rebuilder.rebuild(image_chat["conversation_id"]))
    principal = authenticated_principal_fixture(
        user_id=_USER_ID, tenant_name=os.environ["TENANT"], principal_type="user", token_scopes=[]
    )

    request = _request("And now?", image_chat)
    await chat_preparation._use_vision_model_for_images(request, [], history, principal)
    first = request.model
    again = _request("Again?", image_chat)
    await chat_preparation._use_vision_model_for_images(again, [], history, principal)

    assert first is not None and supports_vision(first)
    assert again.model == first, "the turn model must stay the same while images stay in history"

    rewrite_history = chat_preparation._conversation_history_for_query_rewrite(history)
    assert [message["role"] for message in rewrite_history] == ["user", "assistant"]
    assert "What is in this chart?" in rewrite_history[0]["content"]

    plain = _request("Hi", image_chat)
    await chat_preparation._use_vision_model_for_images(plain, [], [{"role": "user", "content": "Hi"}], principal)
    assert plain.model == _TEXT_ONLY_CHAT_MODEL


def test_every_vision_provider_has_an_image_budget() -> None:
    providers = {get_model_provider(model) for model in get_supported_model_ids() if supports_vision(model)}
    assert providers <= set(PROVIDER_IMAGE_BUDGETS)


async def test_a_refreshed_checkpoint_after_an_image_compaction_persists(
    image_history_client: AsyncClient, image_chat: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the source check rebuilds the leading summary without its image list and refuses the save."""
    file_id = await _upload(image_history_client, image_chat, _png())
    await _user_turn(image_chat, 1, "What is in this chart?", [file_id])
    await _assistant_turn(image_chat, 2, "A red chart.")
    await _user_turn(image_chat, 3, "Thanks.")
    await _assistant_turn(image_chat, 4, "You're welcome.")

    def _summarizer(messages: list[dict[str, Any]]) -> str:
        return f"Summary of {messages[-1]['content'].count('User:')} user messages."

    manager = ConversationMemoryManager(MemoryConfig(keep_messages=2), llm_service=_ScriptedLLM(_summarizer))
    _bind_context(image_chat)
    await manager.compact_history(
        [
            {"role": "system", "content": "You are helpful."},
            *await history_rebuilder.rebuild(image_chat["conversation_id"]),
        ],
        request=SummaryRequest(model=_CLAUDE),
        conversation_id=image_chat["conversation_id"],
        persist_checkpoint=True,
        trigger_reason="test",
    )
    first = MemoryCheckpoint.model_validate(
        await ConversationService.get_memory_checkpoint(image_chat["conversation_id"])
    )
    assert [image.file_id for image in first.summarized_images] == [file_id]

    # The first compaction recorded a timeline event after seq 4; later turns take seqs above it.
    for seq in (20, 22):
        await _user_turn(image_chat, seq, f"Follow-up {seq}")
        await _assistant_turn(image_chat, seq + 1, "Ok.")
    # The checkpoint window preparation sends: the summary (with its image list), then the turns after it.
    window = [
        conversation_summary_message(first),
        *await history_rebuilder.rebuild(image_chat["conversation_id"], min_seq=first.covered_until_seq),
    ]
    root_call_id = f"call_{uuid4().hex[:12]}"
    run = await ConversationService.create_run(
        conversation_id=image_chat["conversation_id"],
        root_call_id=root_call_id,
        user_id=_USER_ID,
        message_id=None,
    )
    async with hold_root_turn(
        tenant_id=os.environ["TENANT"], conversation_id=image_chat["conversation_id"], run_id=run.id
    ) as lease:
        with bind_root_turn(lease):
            _bind_context(image_chat)
            await manager.compact_history(
                [{"role": "system", "content": "You are helpful."}, *window],
                request=SummaryRequest(model=_CLAUDE),
                conversation_id=image_chat["conversation_id"],
                persist_checkpoint=True,
                root_call_id=root_call_id,
                trigger_reason="test",
            )
            refreshed = MemoryCheckpoint.model_validate(
                await ConversationService.get_memory_checkpoint(image_chat["conversation_id"])
            )
            await ConversationService.finalize_run(run.id, status="completed")

    assert refreshed.covered_until_seq > first.covered_until_seq, "the refreshed checkpoint save was refused"
    assert [image.file_id for image in refreshed.summarized_images] == [file_id]


async def test_an_image_attached_twice_sends_its_pixels_once_at_the_newest_occurrence(
    image_history_client: AsyncClient, image_chat: dict[str, str]
) -> None:
    """Fails when a re-attached image is sent at every occurrence or counted once against the budget twice over."""
    image = _png()
    file_id = await _upload(image_history_client, image_chat, image)
    await _user_turn(image_chat, 1, "What is in this chart?", [file_id])
    await _assistant_turn(image_chat, 2, "A red chart.")
    await _referencing_turn(image_chat["conversation_id"], 3, "Same chart again: what color?", [file_id])
    await _assistant_turn(image_chat, 4, "Red.")

    first = await _next_request(image_chat, "Thanks.", model=_CLAUDE)
    again = await _next_request(image_chat, "Thanks.", model=_CLAUDE)

    assert _image_parts(first[1]) == []
    assert f'Image "chart.png" (attachment {file_id}) is attached again later in this conversation' in _texts(first[1])
    assert _image_parts(first[3]) == [{"type": "image_url", "image_url": {"url": _data_url(image), "detail": "high"}}]
    assert json.dumps(again) == json.dumps(first)


def test_a_vision_model_from_a_provider_without_an_image_budget_is_refused_at_registration() -> None:
    vision_model = next(model for model in get_supported_model_ids() if supports_vision(model))
    unbudgeted = copy.deepcopy(get_model_spec(vision_model))
    unbudgeted.provider = "azure"
    with pytest.raises(RuntimeError, match="no image budget"):
        validate_model_specs({"azure/vision-test": unbudgeted}, source="Test policy")


async def test_a_headless_run_over_history_images_runs_on_the_vision_model(
    image_history_client: AsyncClient, image_chat: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an agent run without chat preparation keeps a text-only model while history carries images."""
    use_tenant_model_policy(
        monkeypatch,
        platform_model_policy(enabled={_VISION_MODEL, _CLAUDE, _TEXT_ONLY_CHAT_MODEL}),
        tenant_id=os.environ["TENANT"],
    )
    file_id = await _upload(image_history_client, image_chat, _png())
    await _user_turn(image_chat, 1, "What is in this chart?", [file_id])
    await _assistant_turn(image_chat, 2, "A red chart.")
    history = await history_rebuilder.rebuild(image_chat["conversation_id"])

    agent = Agent(name="HeadlessImageAgent", llm_config={"model": _TEXT_ONLY_CHAT_MODEL})

    async def _request_context(request_context, _context):
        return request_context

    async def _guardrails(**_kwargs):
        return SimpleNamespace(prompt_blocking=(), prompt_background=(), response_blocking=())

    async def _keep(history, **_kwargs):
        return history

    monkeypatch.setattr(agent, "_resolve_selected_tool_definitions", lambda *_a, **_k: [])
    monkeypatch.setattr(agent, "prepare_request_context", _request_context)
    monkeypatch.setattr(agent, "_resolve_and_enforce_prompt_guardrails", _guardrails)
    monkeypatch.setattr(agent, "_build_system_messages", lambda **_kwargs: [])
    monkeypatch.setattr(agent, "_resolve_runtime_context_invariants", lambda _rc: RuntimeContextInvariants())
    monkeypatch.setattr(agent.memory_manager, "compact_history", _keep)
    monkeypatch.setattr("framework.agents.agent_run.start_llmobs_span", lambda *_a, **_k: None)

    context = ExecutionContext(call_id="headless_call", root_call_id="headless_call")
    context.conversation_history = list(history)
    _bind_context(image_chat)
    await agent._prepare_run(
        input="Scheduled check: anything new?",
        context=context,
        execution_start=0.0,
        max_turns=None,
        model=None,
        temperature=None,
        max_tokens=None,
        top_p=None,
        frequency_penalty=None,
        presence_penalty=None,
        response_format=None,
        verbosity=None,
        reasoning_summary=None,
        selected_tools=None,
        request_context=RuntimeContext(memory_enabled=True),
        history_preloaded=True,
    )

    expected = await resolve_vision_model(os.environ["TENANT"], _TEXT_ONLY_CHAT_MODEL)
    assert context.active_model == expected and supports_vision(expected)
