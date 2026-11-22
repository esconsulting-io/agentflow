"""Validator-path coverage for the chat regenerate handler.

Exercises the four HTTP error paths (404 missing, 404 wrong conversation,
400 wrong part type, 409 already-replaced) and the new-conversation 404
path without needing a real database. The chat endpoint's
``_ensure_and_rebuild_history`` runs the validator inline, so the test
mocks just enough of the upstream pipeline (auth, init, conversation
fetch, part fetch) to reach it.

Mirror integration coverage lives in
``tests/integration/test_regenerate_replaced_at.py``; that suite skips
without ``DATABASE_URL``+``TENANT``, which is why we need this fast
unit-level layer.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from app.asgi import app
from app.endpoints import (
    cancellation,
    chat_configuration_events,
    chat_preparation as prep_mod,
    execution as execution_module,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, get_current_user
from framework import cancellation as cancellation_registry
from framework.agents.conversation_memory import build_memory_checkpoint_fingerprint
from framework.database.base import ConversationData, ConversationPartData
from framework.execution import request_lock as request_dedup_module
from framework.execution.request_lock import RequestLockLease
from framework.execution.runtime_context import RuntimeContext
from framework.guardrails.execution import GuardrailExecutionPlan
from framework.knowledge.automatic_search import AutomaticKnowledgeSearch
from framework.memory.auto_recall import AutoRecallOutcome
from framework.models.agent_models import AgentConfig
from framework.models.enums import ExecutionType
from framework.models.kb_retrieval_options import KBRetrievalOptions
from framework.models.memory_policy import MemoryPolicy
from framework.services.conversation_service import ConversationService
from framework.tools.tool_manager import ToolManager
from framework.utils.datetime_utils import utc_now_naive
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.request_lock import grant_request_lock
from tests.fixtures.root_turn import patch_root_turn_ownership
from tests.fixtures.settings import user_settings_fixture
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.unit, pytest.mark.fast]


_TENANT = "test-tenant"
_USER_ID = canonical_test_user_id("auth0|regenerate-tester")
_AGENT_ID = "agent-db-id"
_CONVERSATION_ID = "conv-regen-1"
_OTHER_CONVERSATION_ID = "conv-regen-other"


def _auth_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=_USER_ID,
        email="regen@example.com",
        tenant_name=_TENANT,
    )


def _make_conversation(metadata: dict[str, Any] | None = None) -> ConversationData:
    now = utc_now_naive()
    return ConversationData(
        id=_CONVERSATION_ID,
        origin_type="user_chat",
        user_id=_USER_ID,
        agent_id=_AGENT_ID,
        metadata=metadata if metadata is not None else {},
        created_at=now,
        updated_at=now,
    )


def _make_part(
    *,
    part_id: str = "part-user-1",
    conversation_id: str = _CONVERSATION_ID,
    part_type: str = "user",
    seq: int = 1,
    replaced_at: datetime | None = None,
) -> ConversationPartData:
    return ConversationPartData(
        id=part_id,
        conversation_id=conversation_id,
        part_type=part_type,
        seq=seq,
        content="hello",
        started_at=utc_now_naive(),
        replaced_at=replaced_at,
    )


def test_checkpoint_window_requires_fingerprint_but_ignores_legacy_message_cap():
    agent = SimpleNamespace(config=SimpleNamespace(keep_messages=5))
    conversation = SimpleNamespace(
        metadata={
            ConversationService.MEMORY_CHECKPOINT_METADATA_KEY: {
                "summary_text": "summary",
                "covered_until_seq": 12,
                # Checkpoints written before D8 Phase B may still carry this
                # ignored key; the current reader must not depend on it.
                "max_conversation_messages": 1,
                "keep_messages": 5,
                "fingerprint": build_memory_checkpoint_fingerprint(
                    keep_messages=5, summary_model="openai/gpt-5.4"
                ).model_dump(),
            }
        }
    )

    min_seq, checkpoint = prep_mod._resolve_checkpoint_window(agent, conversation)
    assert min_seq == 12 and checkpoint is not None and checkpoint.summary_text == "summary"

    conversation.metadata[ConversationService.MEMORY_CHECKPOINT_METADATA_KEY].pop("fingerprint")
    assert prep_mod._resolve_checkpoint_window(agent, conversation) == (None, None)


class _StubAgent(SimpleNamespace):
    """Minimal stand-in for the agent object the chat handler expects.

    Only the attributes accessed before ``_ensure_and_rebuild_history``
    runs the validator are populated; downstream attribute access is
    irrelevant because the validator raises before we get there.
    """

    name = "TestAgent"
    role = ExecutionType.AGENT
    tool_manager = ToolManager(agent_name=name)
    config = AgentConfig(
        name=name,
        keep_messages=5,
        memory_policy=MemoryPolicy(),
        kb_retrieval_options=KBRetrievalOptions(),
        retrieval_mode="tool_calls",
    )
    _db_agent_id = "agent-db-id"

    def resolve_selected_tool_names(self, selected_tools: list[str] | None, **_kwargs) -> set[str]:
        return set(selected_tools or [])

    async def bind_runtime_artifact_types(self, request_context) -> frozenset[str]:  # noqa: ARG002
        return frozenset()


@pytest.fixture
def regenerate_client(monkeypatch: pytest.MonkeyPatch):
    """TestClient with the chat pipeline mocked up to the validator block."""

    captured: dict[str, Any] = {
        "marked_replaced_calls": [],
        "invalidated_for": [],
        "fetched_part_ids": [],
        "conversation_metadata": None,
        "marked_replaced_return": 1,
        "agent_run_calls": [],
        "cancel_active_runs_calls": [],
        "auto_skip_calls": [],
        "events": [],
        "cleared_response_chains": [],
        "retired_parts": [],
    }

    async def _override_principal() -> AuthenticatedPrincipal:
        return _auth_user()

    async def _stub_init_authenticated_request(
        *,
        current_user: AuthenticatedPrincipal,
        credentials: Any,
        agent_id: str,
        eval_environment: str | None = None,
        timings_ms: dict[str, float] | None = None,
    ) -> tuple[dict[str, Any], _StubAgent]:
        return user_settings_fixture(), _StubAgent()

    async def _stub_prime_artifact_cache(_tenant_id: str) -> None:
        return None

    async def _stub_resolve_or_create_conversation(*, requested_conversation_id: str | None, **_: Any):
        # Default — return existing conversation; tests that need ``was_created=True``
        # override this fixture-level stub via monkeypatch.
        return execution_module.ConversationResolveResult(
            was_created=False,
            conversation=_make_conversation(metadata=captured["conversation_metadata"]),
        )

    async def _stub_mark_parts_replaced(conversation_id: str, from_seq: int, *, preserve_part_id: str | None) -> int:
        # The admitted regenerate message is newer than the target and must survive the cascade.
        assert preserve_part_id == "msg-new-1"
        captured["marked_replaced_calls"].append((conversation_id, from_seq))
        return captured["marked_replaced_return"]

    async def _stub_mark_conversation_part_replaced(conversation_id: str, part_id: str) -> bool:
        captured["retired_parts"].append((conversation_id, part_id))
        return True

    async def _stub_cancel_active_runs(conversation_id: str, **kwargs: Any) -> list[str]:
        captured["cancel_active_runs_calls"].append((conversation_id, kwargs))
        return []

    async def _stub_auto_skip_pending_question_requests(**kwargs: Any) -> None:
        captured["events"].append("auto_skip_pending_questions")
        captured["auto_skip_calls"].append(kwargs)

    async def _stub_invalidate_checkpoint(conversation_id: str) -> None:
        captured["invalidated_for"].append(conversation_id)

    async def _stub_clear_last_response_id(conversation_id: str) -> None:
        captured["cleared_response_chains"].append(conversation_id)

    async def _stub_get_conversation_part(part_id: str, **_kwargs):
        captured["fetched_part_ids"].append(part_id)
        if part_id.startswith("ctx_chat_configuration_"):
            return captured.get("configuration_parts", {}).get(part_id)
        return captured.get("target_part")

    async def _stub_get_conversation_parts(_conversation_id: str, **_kwargs: Any):
        return []

    async def _stub_rebuild_history(
        _conversation_id: str,
        *,
        parent_call_id: str | None,
        min_seq: int | None,
        conversation: Any | None = None,
    ):
        captured["events"].append("rebuild_history")
        return []

    async def _stub_resolve_entities(_refs: list[Any], *, db: Any) -> list[Any]:  # noqa: ARG001
        return []

    async def _stub_automatic_knowledge_search(*_args: Any, **_kwargs: Any) -> AutomaticKnowledgeSearch:
        return AutomaticKnowledgeSearch(None, ())

    async def _stub_build_prompt_blocks(*_args: Any, **_kwargs: Any) -> tuple[None, list]:
        return None, []

    async def _stub_load_db_prompt_blocks(*_args: Any, **_kwargs: Any) -> list[Any]:
        return []

    async def _stub_recall_archival(**_kwargs: Any) -> AutoRecallOutcome[Any]:
        return AutoRecallOutcome(())

    async def _stub_recall_conversations(**_kwargs: Any) -> AutoRecallOutcome[Any]:
        return AutoRecallOutcome(())

    async def _stub_fetch_user_profile() -> None:
        return None

    async def _stub_load_prompt_configs(_user_id: str) -> dict[str, Any]:
        return {}

    async def _stub_gather_authorized_attachment_contents(
        _attachment_ids: list[str],
        _current_user: AuthenticatedPrincipal,
        **_kwargs: Any,
    ) -> list[dict[str, Any]]:
        return []

    async def _stub_try_acquire_request_lock(**kwargs: Any) -> RequestLockLease:
        return await grant_request_lock(**kwargs)

    async def _stub_release_request_lock(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def _stub_start_conversation_run(**_kwargs: Any) -> str:
        return "run-regenerate-test"

    async def _stub_finish_conversation_run(**_kwargs: Any) -> None:
        return None

    def _stub_build_runtime_kwargs(_request: Any, **_kwargs: Any) -> dict[str, Any]:
        return {}

    def _stub_build_request_context(**_kwargs: Any) -> RuntimeContext:
        return RuntimeContext(memory_enabled=True)

    def _stub_schedule_memory_creation(*_args: Any, **_kwargs: Any) -> None:
        return None

    def _stub_fire_and_forget(coro: Any, *, description: str, on_error: Any = None) -> None:
        _ = (description, on_error)
        coro.close()

    async def _stub_reserve_and_persist(**kwargs: Any) -> tuple[int, None]:
        captured["persist_calls"] = captured.get("persist_calls", []) + [kwargs]
        return 1, None

    async def _stub_reserve_conversation_part_seq_block(_conversation_id: str, *_args: Any, **_kwargs: Any) -> int:
        return 0

    async def _stub_active_conversation_run(_conversation_id: str) -> Any | None:
        return None

    def _capturing_agent_run(self, **run_kwargs: Any):
        captured["agent_run_calls"].append(run_kwargs)

        async def _empty_event_stream():
            return
            yield  # pragma: no cover — make this a generator

        return _empty_event_stream()

    monkeypatch.setattr(prep_mod, "_reserve_seq_and_persist_user_message", _stub_reserve_and_persist)
    monkeypatch.setattr(_StubAgent, "run", _capturing_agent_run, raising=False)
    monkeypatch.setattr(execution_module, "_init_authenticated_request", _stub_init_authenticated_request)
    monkeypatch.setattr(execution_module, "prime_tenant_artifact_types_best_effort", _stub_prime_artifact_cache)
    monkeypatch.setattr(execution_module, "_resolve_or_create_conversation", _stub_resolve_or_create_conversation)
    # Non-regenerate continuations run the turn-serialization guard; no run is in flight.
    monkeypatch.setattr(execution_module, "_active_conversation_run", _stub_active_conversation_run)
    monkeypatch.setattr(prep_mod, "resolve_entities", _stub_resolve_entities)
    monkeypatch.setattr(prep_mod, "automatic_knowledge_search", _stub_automatic_knowledge_search)
    monkeypatch.setattr(prep_mod, "load_db_prompt_blocks", _stub_load_db_prompt_blocks)
    monkeypatch.setattr(prep_mod, "build_registered_prompt_blocks", _stub_build_prompt_blocks)
    monkeypatch.setattr(prep_mod, "auto_recall_archival_memory", _stub_recall_archival)
    monkeypatch.setattr(prep_mod, "auto_recall_conversations", _stub_recall_conversations)
    monkeypatch.setattr(prep_mod, "_fetch_user_profile", _stub_fetch_user_profile)
    monkeypatch.setattr(prep_mod, "_load_prompt_configs", _stub_load_prompt_configs)
    monkeypatch.setattr(
        prep_mod,
        "gather_authorized_attachment_contents",
        _stub_gather_authorized_attachment_contents,
    )
    monkeypatch.setattr(execution_module, "try_acquire_request_lock", _stub_try_acquire_request_lock)
    monkeypatch.setattr(request_dedup_module, "_release_lock", _stub_release_request_lock)
    monkeypatch.setattr(
        execution_module.agent_chat_runtime,
        "start_conversation_run_best_effort",
        _stub_start_conversation_run,
    )
    monkeypatch.setattr(execution_module.agent_chat_runtime, "start_conversation_run", _stub_start_conversation_run)
    patch_root_turn_ownership(monkeypatch, execution_module)
    monkeypatch.setattr(
        execution_module.agent_chat_runtime,
        "settle_conversation_run",
        _stub_finish_conversation_run,
    )
    monkeypatch.setattr(
        execution_module.agent_chat_runtime,
        "auto_skip_pending_question_requests",
        _stub_auto_skip_pending_question_requests,
    )
    monkeypatch.setattr(execution_module, "_build_runtime_kwargs", _stub_build_runtime_kwargs)
    monkeypatch.setattr(
        execution_module,
        "prepare_prompt_guardrails",
        AsyncMock(return_value=GuardrailExecutionPlan()),
    )
    monkeypatch.setattr(prep_mod, "_build_request_context", _stub_build_request_context)
    monkeypatch.setattr(execution_module, "schedule_memory_creation", _stub_schedule_memory_creation)
    monkeypatch.setattr(execution_module, "_conversation_needs_auto_title", lambda _conversation: False)
    monkeypatch.setattr(execution_module, "fire_and_forget", _stub_fire_and_forget)
    monkeypatch.setattr(prep_mod, "cancel_active_runs_for_conversation", _stub_cancel_active_runs)
    monkeypatch.setattr(execution_module, "cancel_active_runs_for_conversation", _stub_cancel_active_runs)
    monkeypatch.setattr(ConversationService, "get_conversation_part", staticmethod(_stub_get_conversation_part))
    monkeypatch.setattr(ConversationService, "get_conversation_parts", staticmethod(_stub_get_conversation_parts))
    monkeypatch.setattr(ConversationService, "mark_parts_replaced_from_seq", staticmethod(_stub_mark_parts_replaced))
    monkeypatch.setattr(
        ConversationService, "mark_conversation_part_replaced", staticmethod(_stub_mark_conversation_part_replaced)
    )
    monkeypatch.setattr(ConversationService, "invalidate_memory_checkpoint", staticmethod(_stub_invalidate_checkpoint))
    monkeypatch.setattr(ConversationService, "clear_last_response_id", staticmethod(_stub_clear_last_response_id))
    monkeypatch.setattr(
        ConversationService,
        "reserve_conversation_part_seq_block",
        staticmethod(_stub_reserve_conversation_part_seq_block),
    )

    # Short-circuit Agent._rebuild_llm_history_from_parts so the happy
    # path doesn't try to hit the database after the validator passes.
    from framework.agents.agent import Agent

    monkeypatch.setattr(Agent, "_rebuild_llm_history_from_parts", staticmethod(_stub_rebuild_history))

    previous_principal = app.dependency_overrides.get(get_current_principal)
    previous_user = app.dependency_overrides.get(get_current_user)
    app.dependency_overrides[get_current_principal] = _override_principal
    app.dependency_overrides[get_current_user] = _override_principal
    try:
        yield TestClient(app), captured
    finally:
        if previous_principal is None:
            app.dependency_overrides.pop(get_current_principal, None)
        else:
            app.dependency_overrides[get_current_principal] = previous_principal
        if previous_user is None:
            app.dependency_overrides.pop(get_current_user, None)
        else:
            app.dependency_overrides[get_current_user] = previous_user


def _chat_payload(**overrides: Any) -> dict[str, Any]:
    base = {
        "message": "regenerate this turn",
        "conversation_id": _CONVERSATION_ID,
        "message_id": "msg-new-1",
        "stream": False,
        "regenerate_after_user_part_id": "part-user-1",
    }
    base.update(overrides)
    return base


def test_regenerate_returns_404_when_target_part_is_missing(regenerate_client) -> None:
    client, captured = regenerate_client
    captured["target_part"] = None  # ConversationService.get_conversation_part returns None

    response = client.post(f"/api/v1/agents/{_AGENT_ID}/chat", json=_chat_payload())

    assert response.status_code == 404
    assert "Regenerate target part not found" in response.text
    assert captured["fetched_part_ids"] == ["part-user-1"]


def test_regenerate_returns_404_when_target_belongs_to_other_conversation(regenerate_client) -> None:
    client, captured = regenerate_client
    captured["target_part"] = _make_part(conversation_id=_OTHER_CONVERSATION_ID)

    response = client.post(f"/api/v1/agents/{_AGENT_ID}/chat", json=_chat_payload())

    assert response.status_code == 404
    assert "Regenerate target part not found" in response.text


def test_regenerate_returns_400_when_target_is_not_user_message(regenerate_client) -> None:
    client, captured = regenerate_client
    captured["target_part"] = _make_part(part_type="agent_text")

    response = client.post(f"/api/v1/agents/{_AGENT_ID}/chat", json=_chat_payload())

    assert response.status_code == 400
    assert "Regenerate target must be a user message" in response.text


def test_regenerate_returns_409_when_target_is_already_replaced(regenerate_client) -> None:
    client, captured = regenerate_client
    captured["target_part"] = _make_part(replaced_at=datetime(2026, 1, 1, tzinfo=timezone.utc))

    response = client.post(f"/api/v1/agents/{_AGENT_ID}/chat", json=_chat_payload())

    assert response.status_code == 409
    assert "Regenerate target has already been replaced" in response.text


def test_regenerate_returns_404_in_new_conversation(regenerate_client, monkeypatch) -> None:
    client, captured = regenerate_client

    async def _resolve_returns_new(*, requested_conversation_id: str | None, **_: Any):
        # Simulate the "no continuation token → fresh conversation" path,
        # which the chat handler treats as a new conversation. Regenerate
        # cannot run there because the target user part does not exist.
        return execution_module.ConversationResolveResult(
            was_created=True,
            conversation=_make_conversation(metadata=captured["conversation_metadata"]),
        )

    monkeypatch.setattr(execution_module, "_resolve_or_create_conversation", _resolve_returns_new)

    # Drop the continuation token so the resolver enters the "create" branch.
    payload = _chat_payload()
    payload.pop("conversation_id")
    response = client.post(f"/api/v1/agents/{_AGENT_ID}/chat", json=payload)

    assert response.status_code == 404
    assert "Cannot regenerate in a new conversation" in response.text
    # ``get_conversation_part`` must not be called when the conversation is new.
    assert captured["fetched_part_ids"] == []


def test_regenerate_marks_parts_replaced_and_invalidates_checkpoint(regenerate_client) -> None:
    """Happy path: a valid persisted user message triggers the cascade
    replace, and the checkpoint is invalidated when target seq <= covered.

    We assert directly on the captured side-effects rather than the
    response body — downstream message persistence in the chat endpoint
    needs a real DB, which is intentionally out of scope for a unit test
    of the validator block.
    """
    client, captured = regenerate_client
    captured["target_part"] = _make_part(seq=5)
    captured["conversation_metadata"] = {
        ConversationService.MEMORY_CHECKPOINT_METADATA_KEY: {
            "summary_text": "earlier summary",
            "covered_until_seq": 10,
        },
    }

    response = client.post(f"/api/v1/agents/{_AGENT_ID}/chat", json=_chat_payload())

    assert response.status_code == 200, response.text
    assert captured["marked_replaced_calls"] == [(_CONVERSATION_ID, 5)]
    assert captured["invalidated_for"] == [_CONVERSATION_ID]


@pytest.mark.parametrize(
    ("switch_during_regeneration", "notice_state", "expected_notice"),
    [
        (False, "active", True),
        (True, "absent", True),
        (False, "different_agent", False),
        (False, "replaced", False),
        (False, "other_conversation", False),
    ],
)
def test_regenerate_retains_the_applied_agent_switch_notice(
    regenerate_client, monkeypatch, switch_during_regeneration, notice_state, expected_notice
) -> None:
    client, captured = regenerate_client
    captured["target_part"] = _make_part(seq=5)
    active_notices: list[ConversationPartData] = []
    if not switch_during_regeneration:
        original_notice = ConversationPartData(
            id="ctx_chat_configuration_part-user-1_root_agent",
            conversation_id=_CONVERSATION_ID,
            part_type="system_event",
            seq=6,
            content="<system_events>original switch</system_events>",
            extra_metadata={
                "trigger_type": "chat_configuration_changed",
                "chat_change_kind": "root_agent",
                "chat_change_to_id": _AGENT_ID,
                "trigger_display": "Switched from Previous Agent to New Agent",
                "show_in_history": False,
            },
        )
        if notice_state == "different_agent":
            original_notice.extra_metadata["chat_change_to_id"] = "unselected-agent"
        elif notice_state == "replaced":
            original_notice.replaced_at = utc_now_naive()
        elif notice_state == "other_conversation":
            original_notice.conversation_id = _OTHER_CONVERSATION_ID
        active_notices.append(original_notice)
        captured["configuration_parts"] = {original_notice.id: original_notice}

    async def resolve_previous_agent_conversation(**_kwargs):
        conversation = _make_conversation()
        conversation.agent_id = "previous-agent" if switch_during_regeneration else _AGENT_ID
        return execution_module.ConversationResolveResult(False, conversation)

    async def switch_agent(conversation, *, agent_id, **_kwargs):
        conversation.agent_id = agent_id
        return conversation

    async def replace_parts(**_kwargs):
        # The real regeneration cascade removes every active row after the
        # source user, including a notice saved prematurely for this request.
        active_notices.clear()
        return 1

    async def save_notice(*, conversation_id, part_id, content, extra_metadata, **_kwargs):
        part = ConversationPartData(
            id=part_id,
            conversation_id=conversation_id,
            part_type="system_event",
            seq=100,
            content=content,
            extra_metadata=extra_metadata,
        )
        active_notices.append(part)
        return part

    monkeypatch.setattr(execution_module, "_resolve_or_create_conversation", resolve_previous_agent_conversation)
    monkeypatch.setattr(execution_module, "_switch_conversation_agent_for_turn", switch_agent)
    monkeypatch.setattr(_StubAgent, "icon", "agent", raising=False)
    monkeypatch.setattr(_StubAgent.config, "label", "New Agent", raising=False)
    monkeypatch.setattr(_StubAgent.config, "icon_color", None, raising=False)
    monkeypatch.setattr(chat_configuration_events, "get_agent_display_name_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(
        chat_configuration_events,
        "get_agent_by_id",
        AsyncMock(
            return_value=SimpleNamespace(
                name="PreviousAgent",
                config=SimpleNamespace(label="Previous Agent"),
            )
        ),
    )
    monkeypatch.setattr(ConversationService, "mark_parts_replaced_from_seq", staticmethod(replace_parts))
    monkeypatch.setattr(ConversationService, "add_system_event_part", staticmethod(save_notice))

    response = client.post(
        f"/api/v1/agents/{_AGENT_ID}/chat",
        json=_chat_payload(
            chat_configuration_changes=[
                {
                    "kind": "root_agent",
                    "from_id": "previous-agent",
                    "to_id": _AGENT_ID,
                }
            ]
            if switch_during_regeneration
            else None
        ),
    )

    assert response.status_code == 200, response.text
    assert [(part.id, part.extra_metadata["trigger_display"]) for part in active_notices] == (
        [("ctx_chat_configuration_msg-new-1_root_agent", "Switched from Previous Agent to New Agent")]
        if expected_notice
        else []
    )


def test_regenerate_marks_replaced_but_skips_checkpoint_when_target_above_covered(regenerate_client) -> None:
    client, captured = regenerate_client
    captured["target_part"] = _make_part(seq=15)
    captured["conversation_metadata"] = {
        ConversationService.MEMORY_CHECKPOINT_METADATA_KEY: {
            "summary_text": "earlier summary",
            "covered_until_seq": 10,
        },
    }

    response = client.post(f"/api/v1/agents/{_AGENT_ID}/chat", json=_chat_payload())

    assert response.status_code == 200, response.text
    assert captured["marked_replaced_calls"] == [(_CONVERSATION_ID, 15)]
    assert captured["invalidated_for"] == []


def test_regenerate_returns_409_when_concurrent_request_won_cascade(regenerate_client) -> None:
    """Race-loser path (Fix 1): the per-conversation request lock keys on
    (conversation_id, message_id), so two regenerates with different
    message_ids run in parallel. Both pass the ``replaced_at is not None``
    check, then race in ``mark_parts_replaced_from_seq``. The loser sees
    ``replaced_count == 0`` and must bail with 409 — not silently persist
    a duplicate turn under the now-superseded ancestor.
    """
    client, captured = regenerate_client
    captured["target_part"] = _make_part(seq=5)
    captured["marked_replaced_return"] = 0  # Sibling request won the cascade.

    response = client.post(f"/api/v1/agents/{_AGENT_ID}/chat", json=_chat_payload())

    assert response.status_code == 409
    assert "concurrently replaced by another request" in response.text
    assert captured["marked_replaced_calls"] == [(_CONVERSATION_ID, 5)]
    # The race loser's admitted message is retired rather than left under the superseded ancestor.
    assert captured["retired_parts"] == [(_CONVERSATION_ID, "msg-new-1")]
    assert captured["agent_run_calls"] == []


def test_regenerate_proceeds_when_replaced_count_is_positive(regenerate_client) -> None:
    """Race-winner happy path (Fix 1): a positive ``replaced_count`` means
    this request's UPDATE actually marked rows, so it owns the regenerate
    and proceeds to persist the new turn.
    """
    client, captured = regenerate_client
    captured["target_part"] = _make_part(seq=5)
    captured["marked_replaced_return"] = 3  # We marked the user msg + 2 follow-up parts.

    response = client.post(f"/api/v1/agents/{_AGENT_ID}/chat", json=_chat_payload())

    assert response.status_code == 200
    assert captured["marked_replaced_calls"] == [(_CONVERSATION_ID, 5)]
    assert len(captured.get("persist_calls", [])) == 1
    assert len(captured["agent_run_calls"]) == 1


def test_regenerate_cancels_active_runs_before_cascade(regenerate_client, monkeypatch) -> None:
    """In-flight runs on the conversation must have their cancel tokens
    flipped BEFORE the cascade marks their rows replaced. Otherwise tools
    keep firing side effects and assistant text keeps streaming into rows
    the cascade has just marked replaced_at.

    Verified by call ordering: the cancel helper is invoked before
    ``mark_parts_replaced_from_seq``.
    """
    client, captured = regenerate_client
    captured["target_part"] = _make_part(seq=5)

    # Track relative ordering by recording into a single "events" list.
    events: list[str] = []

    async def _ordered_cancel(conversation_id: str, **_kwargs: Any) -> list[str]:
        events.append("cancel_active_runs")
        captured["cancel_active_runs_calls"].append((conversation_id, _kwargs))
        return []

    async def _ordered_mark(conversation_id: str, from_seq: int, *, preserve_part_id: str | None) -> int:
        events.append("mark_parts_replaced")
        captured["marked_replaced_calls"].append((conversation_id, from_seq))
        return captured["marked_replaced_return"]

    monkeypatch.setattr(execution_module, "cancel_active_runs_for_conversation", _ordered_cancel)
    monkeypatch.setattr(ConversationService, "mark_parts_replaced_from_seq", staticmethod(_ordered_mark))

    response = client.post(f"/api/v1/agents/{_AGENT_ID}/chat", json=_chat_payload())

    assert response.status_code == 200
    assert events.index("cancel_active_runs") < events.index("mark_parts_replaced")
    assert len(captured["cancel_active_runs_calls"]) == 1
    assert captured["cancel_active_runs_calls"][0][0] == _CONVERSATION_ID
    assert captured["cancel_active_runs_calls"][0][1]["require_settled"] is True


def test_regenerate_preserves_question_history_when_cancellation_is_unconfirmed(regenerate_client, monkeypatch) -> None:
    client, captured = regenerate_client
    captured["target_part"] = _make_part(seq=5)
    monkeypatch.setattr(
        execution_module,
        "cancel_active_runs_for_conversation",
        AsyncMock(
            side_effect=HTTPException(status_code=409, detail="Previous turn cancellation is not confirmed."),
        ),
    )

    response = client.post(f"/api/v1/agents/{_AGENT_ID}/chat", json=_chat_payload())

    assert response.status_code == 409
    assert captured["marked_replaced_calls"] == []
    assert captured.get("persist_calls", []) == []
    assert captured["agent_run_calls"] == []


@pytest.mark.parametrize("has_cancellation_handle", [True, False])
def test_regenerate_preserves_history_for_unregistered_queued_run(
    regenerate_client, monkeypatch, has_cancellation_handle: bool
) -> None:
    client, captured = regenerate_client
    captured["target_part"] = _make_part(seq=5)
    root = RealTestDataFactory.create_unique_id("queued-root") if has_cancellation_handle else None
    monkeypatch.setattr(
        execution_module, "cancel_active_runs_for_conversation", cancellation.cancel_active_runs_for_conversation
    )
    monkeypatch.setattr(
        ConversationService,
        "list_runs",
        AsyncMock(
            return_value=[
                SimpleNamespace(
                    id=RealTestDataFactory.create_unique_id("queued-run"),
                    root_call_id=root,
                    status="queued",
                    metadata={},
                )
            ]
        ),
    )
    # A queued root is absent from both registries, but can still register later.
    monkeypatch.setattr(cancellation_registry, "_read_distributed_active_call", AsyncMock(return_value=None))

    response = client.post(f"/api/v1/agents/{_AGENT_ID}/chat", json=_chat_payload())

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "The previous turn's cancellation is not yet confirmed. Reload the conversation and try again."
    )
    assert captured["marked_replaced_calls"] == []
    assert captured["invalidated_for"] == []
    assert captured.get("persist_calls", []) == []
    assert captured["agent_run_calls"] == []


def test_regenerate_skips_preloaded_last_response(regenerate_client) -> None:
    """Fix 2: after ``invalidate_memory_checkpoint`` rewrites
    ``conversations.metadata``, the local conversation object holds stale
    metadata. The cached ``LAST_RESPONSE_ID_METADATA_KEY`` may also point
    at a turn that was just cascade-replaced. Skip the preload entirely on
    the regenerate path so we never seed ``ResponseChainManager`` with a
    superseded response_id.
    """
    client, captured = regenerate_client
    captured["target_part"] = _make_part(seq=5)
    captured["conversation_metadata"] = {
        ConversationService.LAST_RESPONSE_ID_METADATA_KEY: {
            "provider": "openai",
            "response_id": "resp_stale_123",
        },
    }

    response = client.post(f"/api/v1/agents/{_AGENT_ID}/chat", json=_chat_payload())

    assert response.status_code == 200
    assert len(captured["agent_run_calls"]) == 1
    run_kwargs = captured["agent_run_calls"][0]
    assert run_kwargs["preloaded_last_response"] is None


def test_regenerate_does_not_auto_skip_pending_questions(regenerate_client) -> None:
    client, captured = regenerate_client
    captured["target_part"] = _make_part(seq=5)

    response = client.post(f"/api/v1/agents/{_AGENT_ID}/chat", json=_chat_payload())

    assert response.status_code == 200
    assert captured["auto_skip_calls"] == []


def test_non_regenerate_preloads_last_response(regenerate_client) -> None:
    """Fix 2 regression guard: without ``regenerate_after_user_part_id``,
    the cached ``LAST_RESPONSE_ID_METADATA_KEY`` is read off the
    conversation row and seeded into ``ResponseChainManager``. The
    regenerate-only skip must not bleed into normal chat.
    """
    client, captured = regenerate_client
    captured["conversation_metadata"] = {
        ConversationService.LAST_RESPONSE_ID_METADATA_KEY: {
            "provider": "openai",
            "response_id": "resp_active_123",
            "model": "openai/gpt-5.4",
        },
    }

    payload = _chat_payload()
    payload.pop("regenerate_after_user_part_id")

    response = client.post(f"/api/v1/agents/{_AGENT_ID}/chat", json=payload)

    assert response.status_code == 200
    assert len(captured["agent_run_calls"]) == 1
    run_kwargs = captured["agent_run_calls"][0]
    assert run_kwargs["preloaded_last_response"] == ("openai", "resp_active_123", "openai/gpt-5.4")
    # And the regenerate cascade must not have run on a non-regenerate request.
    assert captured["marked_replaced_calls"] == []
    assert captured["auto_skip_calls"] == [
        {"conversation_id": _CONVERSATION_ID, "user_id": _auth_user().user_id},
    ]
    assert captured["events"].index("auto_skip_pending_questions") < captured["events"].index("rebuild_history")


@pytest.mark.parametrize(
    ("shape", "raw_state"),
    [
        (
            "pre-provenance 2-field state",
            {"provider": "openai", "response_id": "resp_legacy"},
        ),
        (
            "malformed state with an empty response id",
            {"provider": "openai", "response_id": "", "model": "openai/gpt-5.4"},
        ),
    ],
)
def test_non_regenerate_clears_unreadable_response_chain_state(regenerate_client, shape, raw_state) -> None:
    """Any persisted chain state the deserializer rejects is cleared and warned once.

    The endpoint used to sort rejected states into "expected legacy shape"
    (INFO) and "genuinely malformed" (WARNING). Both take the identical
    recovery -- clear the state and replay canonical history -- so the split
    only changed a log level, and the field ``event`` already tells a reader
    which line fired.
    """
    client, captured = regenerate_client
    captured["conversation_metadata"] = {ConversationService.LAST_RESPONSE_ID_METADATA_KEY: raw_state}
    payload = _chat_payload()
    payload.pop("regenerate_after_user_part_id")

    with patch.object(prep_mod.logger, "warning") as log_warning:
        response = client.post(f"/api/v1/agents/{_AGENT_ID}/chat", json=payload)

    assert response.status_code == 200, shape
    assert captured["cleared_response_chains"] == [_CONVERSATION_ID]
    assert captured["agent_run_calls"][0]["preloaded_last_response"] is None

    cleared_calls = [
        call
        for call in log_warning.call_args_list
        if call.kwargs.get("event") == "chat.response_chain_malformed_state_cleared"
    ]
    assert len(cleared_calls) == 1
    assert cleared_calls[0].args[0] == (
        "Clearing unreadable persisted response-chain state; restarting chain from canonical history"
    )
    assert cleared_calls[0].kwargs["data"] == {"conversation_id": _CONVERSATION_ID}


@pytest.mark.parametrize("failure", ["lookup", "write"])
def test_root_notice_failure_does_not_discard_model_notice(regenerate_client, monkeypatch, failure):
    client, captured = regenerate_client
    notices = []

    async def resolve(**_kwargs):
        conversation = _make_conversation()
        conversation.agent_id = "previous-agent"
        return execution_module.ConversationResolveResult(False, conversation)

    async def switch(conversation, *, agent_id, **_kwargs):
        conversation.agent_id = agent_id
        return conversation

    async def save_notice(*, extra_metadata, **kwargs):
        if failure == "write" and extra_metadata["chat_change_kind"] == "root_agent":
            raise RuntimeError("temporary root-agent notice write failure")
        notices.append(extra_metadata)
        return None

    monkeypatch.setattr(execution_module, "_resolve_or_create_conversation", resolve)
    monkeypatch.setattr(execution_module, "_switch_conversation_agent_for_turn", switch)
    monkeypatch.setattr(_StubAgent, "icon", "agent", raising=False)
    monkeypatch.setattr(_StubAgent.config, "label", "New Agent", raising=False)
    monkeypatch.setattr(_StubAgent.config, "icon_color", None, raising=False)
    monkeypatch.setattr(chat_configuration_events, "get_agent_display_name_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(
        chat_configuration_events,
        "get_agent_by_id",
        AsyncMock(return_value=SimpleNamespace(name="PreviousAgent", config=SimpleNamespace(label="Previous Agent"))),
    )
    monkeypatch.setattr(ConversationService, "add_system_event_part", staticmethod(save_notice))
    if failure == "lookup":
        monkeypatch.setattr(
            chat_configuration_events, "get_agent_by_id", AsyncMock(side_effect=RuntimeError("lookup failed"))
        )
    response = client.post(
        f"/api/v1/agents/{_AGENT_ID}/chat",
        json={
            "message": "Switch both",
            "conversation_id": "conv-regen-1",
            "message_id": "msg-both",
            "stream": False,
            "model": "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0",
            "chat_configuration_changes": [
                {"kind": "root_agent", "from_id": "previous-agent", "to_id": _AGENT_ID},
                {
                    "kind": "model",
                    "from_id": "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
                    "to_id": "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0",
                    "from_reasoning": {"mode": "omitted"},
                    "to_reasoning": {"mode": "omitted"},
                },
            ],
        },
    )
    assert response.status_code == 200, response.text
    assert len(notices) == 1, "Root-agent notice failure also discarded the independent model notice"
    assert notices[0]["chat_change_kind"] == "model"
