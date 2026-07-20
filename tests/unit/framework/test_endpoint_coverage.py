"""
Unit tests for app/endpoints/ request validation.

Focuses on real validation behavior: rejected fields, model override
validation, and required field enforcement.
"""

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
import uuid

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

import app.endpoints.chat_preparation as chat_preparation_endpoint
import app.endpoints.execution as execution_endpoint
from app.endpoints.execution import (
    _apply_direct_sub_agent_setting_defaults,
    _apply_user_setting_defaults,
    _record_agent_run_dispatch_latency,
)
from app.endpoints.management import _build_tool_info
from app.endpoints.shared import (
    CONTEXT_REFS_MAX_ITEMS,
    REQUEST_ID_LIST_MAX_ITEMS,
    SESSION_CONTEXT_MAX_STRING_CHARS,
    AgentConfigUpdate,
    BaseAgentRequest,
    MemoryPolicy,
    ReflectionCapabilityRequest,
    SubAgentCallRequest,
    SystemPromptPreviewRequest,
    ToolCallRequest,
    ToolGenerationRequest,
    recall_archival_for_memory_policy,
    recall_conversations_for_memory_policy,
)
from app.endpoints.subagents import SubAgentCreateRequest, SubAgentUpdateRequest
from framework.agent_request_options import (
    AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS,
    SELECTED_TOOLS_FIELD_DESCRIPTION,
    AgentRequestOptions,
)
from framework.llm.model_registry import get_supported_model_ids, is_supported_model
from framework.models.enums import ExecutionType
from framework.services.settings_service import DEFAULT_SETTINGS, SettingsService
from framework.tools.tool import Tool

pytestmark = [pytest.mark.unit, pytest.mark.smoke]


def _user_settings(overrides: dict[str, Any]) -> dict[str, Any]:
    return SettingsService._deep_merge(DEFAULT_SETTINGS, overrides)


class TestRemovedFieldsRejected:
    """Verify that removed fields raise ValidationError."""

    def test_conversation_history_rejected_on_all_request_types(self):
        """conversation_history is removed from all request models."""
        with pytest.raises(ValidationError, match="conversation_history"):
            ReflectionCapabilityRequest(
                original_query="Test capability query",
                response="Test capability response",
                conversation_history=[{"role": "user", "content": "Previous message"}],
            )

        with pytest.raises(ValidationError, match="conversation_history"):
            BaseAgentRequest(
                message="Test message",
                conversation_id="conv-123",
                message_id="msg-456",
                conversation_history=[{"role": "user", "content": "removed-field"}],
            )

        with pytest.raises(ValidationError, match="conversation_history"):
            ToolCallRequest(
                arguments={"x": 1},
                conversation_id="conv-123",
                message_id="msg-456",
                conversation_history=[{"role": "user", "content": "removed-field"}],
            )

    def test_reflection_capability_request_rejects_removed_retrieval_options(self):
        with pytest.raises(ValidationError, match="knowledge_bases"):
            ReflectionCapabilityRequest(
                original_query="refund policy",
                response="The policy is...",
                knowledge_bases=["kb_123"],
                limit=5,
                search_type="hybrid",
            )

    def test_reflection_capability_request_rejects_ignored_query_field(self):
        with pytest.raises(ValidationError) as exc_info:
            ReflectionCapabilityRequest(
                query="refund policy",
                original_query="refund policy",
                response="The policy is...",
            )
        assert any(
            error["loc"] == ("query",) and error["type"] == "extra_forbidden" for error in exc_info.value.errors()
        )

    def test_reflection_capability_request_rejects_empty_original_query(self):
        with pytest.raises(ValidationError, match="original_query"):
            ReflectionCapabilityRequest(original_query="", response="A draft response")

    def test_sub_agent_request_rejects_removed_reset_conversation_history(self):
        """Sub-agent request no longer accepts reset_conversation_history."""
        with pytest.raises(ValidationError, match="reset_conversation_history"):
            SubAgentCallRequest(
                message="Run sub-agent",
                conversation_id="conv-123",
                message_id="msg-456",
                reset_conversation_history=True,
            )

    def test_system_prompt_preview_rejects_unknown_fields(self):
        with pytest.raises(ValidationError, match="block_ids"):
            SystemPromptPreviewRequest(message="Preview this", block_ids=["role"])

    def test_sub_agent_request_accepts_response_preference_overrides(self):
        request = SubAgentCallRequest(
            message="Run sub-agent",
            conversation_id="conv-123",
            message_id="msg-456",
            voice="friendly",
            style="step-by-step",
            verbosity="high",
        )

        assert request.voice == "friendly"
        assert request.style == "step-by-step"
        assert request.verbosity == "high"

    def test_sub_agent_request_rejects_non_canonical_response_preferences(self):
        with pytest.raises(ValidationError, match="voice must be one of"):
            SubAgentCallRequest(message="Run sub-agent", voice="Friendly")

        with pytest.raises(ValidationError, match="style must be one of"):
            SubAgentCallRequest(message="Run sub-agent", style="step_by_step")

        with pytest.raises(ValidationError, match="verbosity must be one of"):
            SubAgentCallRequest(message="Run sub-agent", verbosity="HIGH")

    def test_chat_request_accepts_conversation_capability_toggles(self):
        """Capabilities are conversation-specific request overrides."""
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-456",
            enable_reflection=False,
        )

        assert request.enable_reflection is False

    def test_agent_config_update_accepts_admin_capability_toggles(self):
        """Admin config updates can persist agent-level capability flags."""
        request = AgentConfigUpdate(
            enable_reflection=False,
            max_reflection_attempts=2,
        )

        assert request.enable_reflection is False
        assert request.max_reflection_attempts == 2

    def test_agent_config_update_accepts_full_tool_catalog(self):
        tool_ids = [str(uuid.uuid4()) for _ in range(90)]

        assert AgentConfigUpdate(tool_ids=tool_ids).tool_ids == tool_ids

        with pytest.raises(
            ValidationError,
            match=f"cannot contain more than {AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS} entries",
        ):
            AgentConfigUpdate(tool_ids=[str(uuid.uuid4()) for _ in range(AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS + 1)])

    def test_max_reflection_attempts_clamps_above_ceiling(self):
        """A config write above the ceiling saturates down (does not fail)."""
        from config.settings import REFLECTION_ATTEMPTS_CEILING

        request = AgentConfigUpdate(max_reflection_attempts=REFLECTION_ATTEMPTS_CEILING + 100)
        assert request.max_reflection_attempts == REFLECTION_ATTEMPTS_CEILING

    def test_max_reflection_attempts_clamps_negative_to_zero(self):
        """Negative attempts saturate to 0 (reflection disabled), not a 422."""
        request = AgentConfigUpdate(max_reflection_attempts=-5)
        assert request.max_reflection_attempts == 0

    def test_max_reflection_attempts_zero_passes_through(self):
        """``0`` is a valid in-range value and is preserved unchanged."""
        request = AgentConfigUpdate(max_reflection_attempts=0)
        assert request.max_reflection_attempts == 0

    def test_max_reflection_attempts_in_range_passes_through(self):
        """An in-range value is preserved unchanged by the clamp."""
        from config.settings import REFLECTION_ATTEMPTS_CEILING

        request = AgentConfigUpdate(max_reflection_attempts=REFLECTION_ATTEMPTS_CEILING)
        assert request.max_reflection_attempts == REFLECTION_ATTEMPTS_CEILING

    def test_max_reflection_attempts_none_passes_through(self):
        """An omitted attempts field stays ``None`` (no clamp applied)."""
        request = AgentConfigUpdate(enable_reflection=True)
        assert request.max_reflection_attempts is None

    def test_chat_request_does_not_default_reflection_from_user_settings(self):
        """Admin-controlled reflection must not be populated from user settings."""
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-456",
        )

        _apply_user_setting_defaults(
            request,
            _user_settings({"capabilities": {"enableReflection": True}}),
            include_model=False,
        )

        assert request.enable_reflection is None
        assert request.memory_policy is None

    def test_chat_request_applies_reasoning_defaults_from_user_settings(self):
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-456",
        )

        _apply_user_setting_defaults(
            request,
            _user_settings({"general": {"reasoningEffort": "low", "reasoningSummary": "concise"}}),
            include_model=False,
        )

        assert request.reasoning_effort == "low"
        assert request.reasoning_summary == "concise"

    def test_chat_request_applies_memory_recall_defaults_from_user_settings(self):
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-456",
        )

        _apply_user_setting_defaults(
            request,
            _user_settings(
                {
                    "capabilities": {
                        "archivalAutoRecall": True,
                        "conversationAutoRecall": False,
                    }
                }
            ),
            include_model=False,
        )

        assert request.memory_policy == MemoryPolicy(
            archival_auto_recall=True,
            conversation_auto_recall=False,
        )

    def test_chat_request_preserves_explicit_memory_policy(self):
        explicit_policy = MemoryPolicy(
            archival_auto_recall=False,
            conversation_auto_recall=True,
            min_score=0.4,
        )
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-456",
            memory_policy=explicit_policy,
        )

        _apply_user_setting_defaults(
            request,
            _user_settings(
                {
                    "capabilities": {
                        "archivalAutoRecall": True,
                        "conversationAutoRecall": False,
                    }
                }
            ),
            include_model=False,
        )

        assert request.memory_policy is explicit_policy

    def test_direct_sub_agent_request_can_skip_reasoning_defaults_from_user_settings(self):
        user_settings = _user_settings({"general": {"reasoningEffort": "high", "reasoningSummary": "detailed"}})
        request_without_overrides = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-456",
        )

        _apply_user_setting_defaults(
            request_without_overrides,
            user_settings,
            include_model=False,
            include_reasoning_defaults=False,
        )

        assert request_without_overrides.reasoning_effort is None
        assert request_without_overrides.reasoning_summary is None

        request_with_overrides = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-456",
            reasoning_effort="medium",
            reasoning_summary="auto",
        )

        _apply_user_setting_defaults(
            request_with_overrides,
            user_settings,
            include_model=False,
            include_reasoning_defaults=False,
        )

        assert request_with_overrides.reasoning_effort == "medium"
        assert request_with_overrides.reasoning_summary == "auto"

    def test_direct_sub_agent_request_defaults_reasoning_from_sub_agent_settings(self):
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-456",
        )

        _apply_direct_sub_agent_setting_defaults(
            request,
            _user_settings(
                {
                    "general": {"reasoningEffort": "high", "reasoningSummary": "detailed"},
                    "model": {"subAgentReasoningEffort": "none"},
                }
            ),
        )

        assert request.reasoning_effort == "none"
        assert request.reasoning_summary is None

    def test_direct_sub_agent_request_preserves_null_reasoning_without_sub_agent_setting(self):
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-456",
        )

        _apply_direct_sub_agent_setting_defaults(
            request,
            _user_settings({"general": {"reasoningEffort": "high", "reasoningSummary": "detailed"}}),
        )

        assert request.reasoning_effort is None
        assert request.reasoning_summary is None

    def test_sub_agent_reasoning_default_setting_is_nullable(self):
        from framework.services.settings_service import DEFAULT_SETTINGS

        assert DEFAULT_SETTINGS["model"]["subAgentReasoningEffort"] is None

    def test_chat_request_user_model_default_applies_when_no_explicit_model(self):
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-456",
        )

        _apply_user_setting_defaults(
            request,
            _user_settings(
                {
                    "model": {"selectedModel": "openai/gpt-5.4"},
                    "general": {"reasoningEffort": "high", "reasoningSummary": "detailed"},
                }
            ),
            include_model=True,
        )

        assert request.model == "openai/gpt-5.4"
        assert request.reasoning_effort == "high"
        assert request.reasoning_summary == "detailed"

    def test_chat_preparation_timing_emits_bounded_histogram(self, monkeypatch):
        histogram_calls: list[tuple[str, float, list[str] | None]] = []

        def record_histogram(metric: str, value: float, tags: list[str] | None = None) -> None:
            histogram_calls.append((metric, value, tags))

        monkeypatch.setattr(chat_preparation_endpoint, "safe_histogram", record_histogram)

        chat_preparation_endpoint._emit_preparation_timing("persist_user_message", 12.3, surface="direct_sub_agent")

        assert histogram_calls == [
            (
                "chat_preparation.duration_ms",
                12.3,
                ["step:persist_user_message", "surface:direct_sub_agent"],
            )
        ]

    def test_agent_run_dispatch_latency_records_total_and_post_prep_gap(self, monkeypatch):
        now = 1000.25
        monkeypatch.setattr(execution_endpoint.time, "perf_counter", lambda: now)
        from framework.execution.runtime_context import RuntimeContext

        request_context = RuntimeContext(
            preparation_timings_ms={
                "endpoint_preflight": 100.0,
                "total": 125.0,
            }
        )

        dispatch_ms = _record_agent_run_dispatch_latency(request_context, request_started_at=1000.0)

        assert dispatch_ms == 250.0
        assert request_context.latency_timings_ms == {
            "request_to_agent_run": 250.0,
            "prep_to_agent_run": 25.0,
        }

    @pytest.mark.asyncio
    async def test_prompt_block_source_timeout_preserves_preloaded_db_rows(self, monkeypatch):
        """A dynamic block timeout must not drop already-loaded DB static blocks."""
        db_rows = [
            {
                "name": "dynamic_override",
                "type": "dynamic",
                "agents": ["OtherAgent"],
                "owner_agent_id": None,
                "enabled": False,
            },
            {
                "name": "static_other",
                "type": "static",
                "agents": ["OtherAgent"],
                "owner_agent_id": None,
                "enabled": True,
            },
            {
                "name": "static_agent",
                "type": "static",
                "agents": ["Agent"],
                "owner_agent_id": None,
                "enabled": True,
            },
            {
                "name": "disabled_static_agent",
                "type": "static",
                "agents": ["Agent"],
                "owner_agent_id": None,
                "enabled": False,
            },
        ]
        agent = SimpleNamespace(name="Agent", _db_agent_id="agent-db-id")

        async def _never_finishes(*_args, **_kwargs):
            await asyncio.Event().wait()

        monkeypatch.setattr(chat_preparation_endpoint, "build_registered_prompt_blocks", _never_finishes)
        monkeypatch.setattr(chat_preparation_endpoint, "_GATHER_TIMEOUT_CONTEXT_BLOCKS", 0.001)

        snapshot, rows = await chat_preparation_endpoint._build_prompt_block_sources_for_agent(
            agent,
            prompt_configs={},
            preload_only=False,
            label="test_prompt_blocks",
            db_prompt_blocks=db_rows,
        )

        assert snapshot is None
        # Unregistered dynamic rows targeted at other agents are runtime
        # template blocks for those agents only; the timeout fallback keeps
        # exactly this agent's rows.
        assert rows == [db_rows[2], db_rows[3]]

    def test_memory_policy_is_strict_and_bounded(self):
        request = BaseAgentRequest(
            message="Test",
            conversation_id="conv-123",
            message_id="msg-456",
            memory_policy=MemoryPolicy(archival_auto_recall=True, archival_limit=5, min_score=0.25),
        )

        assert request.memory_policy is not None
        assert request.memory_policy.archival_auto_recall is True
        assert request.memory_policy.archival_limit == 5
        assert request.memory_policy.min_score == 0.25
        # Stage 3 unified the score threshold so the same value gates both
        # archival recall and (Stage 4) conversation auto-recall.
        assert request.memory_policy.conversation_auto_recall is False
        assert request.memory_policy.conversation_limit == 1
        assert request.memory_policy.conversation_max_chars == 3000

        with pytest.raises(ValidationError, match="archival_auto_recall"):
            MemoryPolicy(archival_auto_recall="ranked")

        with pytest.raises(ValidationError, match="archival_limit"):
            MemoryPolicy(archival_limit=0)

        with pytest.raises(ValidationError, match="unknown_field"):
            MemoryPolicy(unknown_field=False)  # type: ignore[call-arg]

    @pytest.mark.asyncio
    async def test_recall_archival_for_memory_policy_uses_auto_policy(self, monkeypatch):
        recall_archival_mock = AsyncMock(return_value=["Acme deadline is May 12."])
        monkeypatch.setattr("framework.memory.memory_service.recall_archival", recall_archival_mock)

        result = await recall_archival_for_memory_policy(
            memory_policy=MemoryPolicy(archival_auto_recall=True, archival_limit=3, min_score=0.25),
            user_id="auth0|user",
            message="What about Acme?",
            agent_id="agent-123",
            timeout_sec=1.0,
            label="test archival_recall",
        )

        assert result == ["Acme deadline is May 12."]
        recall_archival_mock.assert_awaited_once_with(
            "auth0|user",
            "What about Acme?",
            agent_id="agent-123",
            limit=3,
            min_score=0.25,
        )

    @pytest.mark.asyncio
    async def test_recall_archival_for_memory_policy_skips_without_auto_policy(self, monkeypatch):
        recall_archival_mock = AsyncMock(return_value=["unused"])
        monkeypatch.setattr("framework.memory.memory_service.recall_archival", recall_archival_mock)

        result = await recall_archival_for_memory_policy(
            memory_policy=MemoryPolicy(),
            user_id="auth0|user",
            message="What about Acme?",
            agent_id="agent-123",
            timeout_sec=1.0,
        )

        assert result is None
        recall_archival_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_recall_archival_for_memory_policy_empty_query_returns_none(self, monkeypatch):
        """Whitespace turns must not trigger archival recall's view-all empty-query mode."""
        recall_archival_mock = AsyncMock(return_value=["unrelated stored memory"])
        monkeypatch.setattr("framework.memory.memory_service.recall_archival", recall_archival_mock)

        result = await recall_archival_for_memory_policy(
            memory_policy=MemoryPolicy(archival_auto_recall=True),
            user_id="auth0|user",
            message="   \t  \n",
            agent_id="agent-123",
            timeout_sec=1.0,
        )

        assert result is None
        recall_archival_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_recall_archival_for_memory_policy_normalizes_empty_list_to_none(self, monkeypatch):
        """Empty-result short-circuit: stored blocks but none clear ``min_score`` → None.

        Load-bearing for the token-saving invariant. The reminder-injection guard
        in execution.py uses ``if results:``, so ``[]`` would also work — but the
        contract is that this layer converts both nullish forms to ``None`` so the
        guard is unambiguous.
        """
        recall_archival_mock = AsyncMock(return_value=[])
        monkeypatch.setattr("framework.memory.memory_service.recall_archival", recall_archival_mock)

        result = await recall_archival_for_memory_policy(
            memory_policy=MemoryPolicy(archival_auto_recall=True),
            user_id="auth0|user",
            message="nothing-matches",
            agent_id="agent-123",
            timeout_sec=1.0,
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_recall_archival_for_memory_policy_passes_none_through(self, monkeypatch):
        """Underlying ``recall_archival`` returns ``None`` when no memories exist at all."""
        recall_archival_mock = AsyncMock(return_value=None)
        monkeypatch.setattr("framework.memory.memory_service.recall_archival", recall_archival_mock)

        result = await recall_archival_for_memory_policy(
            memory_policy=MemoryPolicy(archival_auto_recall=True),
            user_id="auth0|user",
            message="anything",
            agent_id="agent-123",
            timeout_sec=1.0,
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_recall_conversations_for_memory_policy_uses_auto_policy(self, monkeypatch):
        """Happy path: opted-in policy threads through to the FTS search.

        FTS is asked for ``conversation_limit + overfetch_buffer`` candidates
        so the downstream renderer can still hit the requested section count
        when a few matches fail ``_rebuild_llm_history_from_parts``.
        """
        from app.endpoints.shared import _CONVERSATION_RECALL_OVERFETCH_BUFFER

        match_sentinel = object()
        search_mock = AsyncMock(return_value=[match_sentinel])
        monkeypatch.setattr(
            "framework.services.conversation_service.ConversationService.search_conversations_for_recall",
            search_mock,
        )

        result = await recall_conversations_for_memory_policy(
            memory_policy=MemoryPolicy(
                conversation_auto_recall=True,
                conversation_limit=2,
                min_score=0.20,
            ),
            user_id="auth0|user",
            agent_id="agent-123",
            query="When does Acme renewal close?",
            timeout_sec=1.0,
        )

        assert result == [match_sentinel]
        search_mock.assert_awaited_once()
        _, kwargs = search_mock.call_args
        assert kwargs["user_id"] == "auth0|user"
        assert kwargs["agent_id"] == "agent-123"
        assert kwargs["limit"] == 2 + _CONVERSATION_RECALL_OVERFETCH_BUFFER
        assert kwargs["min_score"] == 0.20

    @pytest.mark.asyncio
    async def test_recall_conversations_for_memory_policy_disabled_by_default(self, monkeypatch):
        search_mock = AsyncMock(return_value=[object()])
        monkeypatch.setattr(
            "framework.services.conversation_service.ConversationService.search_conversations_for_recall",
            search_mock,
        )

        result = await recall_conversations_for_memory_policy(
            memory_policy=MemoryPolicy(),  # default: conversation_auto_recall=False
            user_id="auth0|user",
            agent_id="agent-123",
            query="anything",
            timeout_sec=1.0,
        )

        assert result is None
        search_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_recall_conversations_for_memory_policy_no_policy_returns_none(self, monkeypatch):
        search_mock = AsyncMock(return_value=[object()])
        monkeypatch.setattr(
            "framework.services.conversation_service.ConversationService.search_conversations_for_recall",
            search_mock,
        )

        result = await recall_conversations_for_memory_policy(
            memory_policy=None,
            user_id="auth0|user",
            agent_id="agent-123",
            query="anything",
        )

        assert result is None
        search_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_recall_conversations_for_memory_policy_empty_query_returns_none(self, monkeypatch):
        """Whitespace queries can't produce useful FTS matches — short-circuit early."""
        search_mock = AsyncMock(return_value=[object()])
        monkeypatch.setattr(
            "framework.services.conversation_service.ConversationService.search_conversations_for_recall",
            search_mock,
        )

        result = await recall_conversations_for_memory_policy(
            memory_policy=MemoryPolicy(conversation_auto_recall=True),
            user_id="auth0|user",
            agent_id="agent-123",
            query="   \t  \n",
        )

        assert result is None
        search_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_recall_conversations_for_memory_policy_no_matches_returns_none(self, monkeypatch):
        """Empty FTS result list collapses to ``None`` so the reminder is skipped."""
        search_mock = AsyncMock(return_value=[])
        monkeypatch.setattr(
            "framework.services.conversation_service.ConversationService.search_conversations_for_recall",
            search_mock,
        )

        result = await recall_conversations_for_memory_policy(
            memory_policy=MemoryPolicy(conversation_auto_recall=True),
            user_id="auth0|user",
            agent_id="agent-123",
            query="nothing matches above min_score",
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_recall_conversations_for_memory_policy_swallows_exceptions(self, monkeypatch):
        """Best-effort enrichment: any FTS failure logs + returns None, never raises."""
        search_mock = AsyncMock(side_effect=RuntimeError("FTS backend offline"))
        monkeypatch.setattr(
            "framework.services.conversation_service.ConversationService.search_conversations_for_recall",
            search_mock,
        )

        result = await recall_conversations_for_memory_policy(
            memory_policy=MemoryPolicy(conversation_auto_recall=True),
            user_id="auth0|user",
            agent_id="agent-123",
            query="anything",
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_recall_conversations_for_memory_policy_times_out(self, monkeypatch):
        import asyncio

        async def _hang(*_args, **_kwargs):
            await asyncio.sleep(10)

        monkeypatch.setattr(
            "framework.services.conversation_service.ConversationService.search_conversations_for_recall",
            _hang,
        )

        result = await recall_conversations_for_memory_policy(
            memory_policy=MemoryPolicy(conversation_auto_recall=True),
            user_id="auth0|user",
            agent_id="agent-123",
            query="anything",
            timeout_sec=0.05,
        )

        assert result is None

    @pytest.mark.asyncio
    async def test_archival_and_conversation_recalls_run_concurrently(self, monkeypatch):
        """Stage 5 invariant: both recall paths share one ``asyncio.gather`` slot.

        With each underlying retrieval delayed by 3s, the gather must complete in
        ~3s (parallel), not ~6s (sequential). The chat and sub-agent endpoints
        wrap both helpers in the same ``asyncio.gather`` call; this test exercises
        the same primitive against the public helper API so a regression that
        accidentally serializes them (e.g. an ``await`` slipped between the two
        gather tasks) trips the assertion.
        """
        import asyncio
        import time

        delay = 3.0

        async def _delayed_archival(*_args, **_kwargs):
            await asyncio.sleep(delay)
            return ["archival hit"]

        async def _delayed_conversations(*_args, **_kwargs):
            await asyncio.sleep(delay)
            return [object()]  # truthy sentinel — only count is asserted

        monkeypatch.setattr("framework.memory.memory_service.recall_archival", _delayed_archival)
        monkeypatch.setattr(
            "framework.services.conversation_service.ConversationService.search_conversations_for_recall",
            _delayed_conversations,
        )

        policy = MemoryPolicy(archival_auto_recall=True, conversation_auto_recall=True)

        start = time.perf_counter()
        archival_result, conversation_result = await asyncio.gather(
            recall_archival_for_memory_policy(
                memory_policy=policy,
                user_id="auth0|user",
                message="Acme renewal",
                agent_id="agent-123",
                timeout_sec=5.0,
                label="parallel test archival",
            ),
            recall_conversations_for_memory_policy(
                memory_policy=policy,
                user_id="auth0|user",
                agent_id="agent-123",
                query="Acme renewal",
                timeout_sec=5.0,
                label="parallel test conversations",
            ),
        )
        elapsed = time.perf_counter() - start

        assert archival_result == ["archival hit"]
        assert conversation_result is not None and len(conversation_result) == 1
        # Generous ceiling: 3s of overlapping sleep + small scheduling overhead.
        # Sequential execution would land near 6s, well above this bound.
        assert elapsed < 4.0, f"Recalls did not run concurrently: elapsed={elapsed:.2f}s"


class TestModelOverrideValidation:
    """Test model override and image_detail validation."""

    def test_model_fields_advertise_supported_model_enum(self):
        """Public request schemas should expose the same model allowlist they validate."""
        for request_model in (BaseAgentRequest, SystemPromptPreviewRequest, ToolGenerationRequest):
            model_schema = request_model.model_json_schema()["properties"]["model"]
            enum_values = next(option["enum"] for option in model_schema["anyOf"] if "enum" in option)
            assert enum_values == get_supported_model_ids()

    def test_valid_model_accepted_invalid_rejected(self):
        """Valid models pass; unsupported models raise ValueError."""
        valid_request = BaseAgentRequest(
            message="Test",
            conversation_id="conv-123",
            message_id="msg-456",
            model="openai/gpt-5.4-mini",
        )
        assert valid_request.model == "openai/gpt-5.4-mini"

        with pytest.raises(ValueError, match="Unsupported model"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                model="claude-3",
            )

    def test_chat_configuration_changes_are_strict_and_unique(self):
        request = BaseAgentRequest(
            message="Test",
            conversation_id="conv-123",
            message_id="msg-456",
            model="openai/gpt-5.5",
            chat_configuration_changes=[
                {
                    "kind": "model",
                    "from_id": "openai/gpt-5.4",
                    "to_id": "openai/gpt-5.5",
                    "from_reasoning_effort": "low",
                    "to_reasoning_effort": "low",
                },
                {
                    "kind": "root_agent",
                    "from_id": "agent-old",
                    "to_id": "agent-new",
                },
            ],
        )

        assert [change.kind for change in request.chat_configuration_changes or []] == [
            "model",
            "root_agent",
        ]

        with pytest.raises(ValidationError, match="duplicate kinds"):
            BaseAgentRequest(
                message="Test",
                message_id="msg-456",
                chat_configuration_changes=[
                    {
                        "kind": "model",
                        "from_id": "openai/gpt-5.4",
                        "to_id": "openai/gpt-5.5",
                        "from_reasoning_effort": "low",
                        "to_reasoning_effort": "low",
                    },
                    {
                        "kind": "model",
                        "from_id": "openai/gpt-5.4-mini",
                        "to_id": "openai/gpt-5.5",
                        "from_reasoning_effort": "low",
                        "to_reasoning_effort": "low",
                    },
                ],
            )

        with pytest.raises(
            ValidationError,
            match="to_reasoning_effort",
        ):
            BaseAgentRequest(
                message="Test",
                message_id="msg-456",
                chat_configuration_changes=[
                    {
                        "kind": "model",
                        "from_id": "openai/gpt-5.5",
                        "to_id": "openai/gpt-5.5",
                        "from_reasoning_effort": "low",
                        "to_reasoning_effort": "turbo",
                    },
                ],
            )

        with pytest.raises(ValidationError, match="from_reasoning_effort"):
            BaseAgentRequest(
                message="Test",
                message_id="msg-456",
                chat_configuration_changes=[
                    {
                        "kind": "model",
                        "from_id": "openai/gpt-5.4",
                        "to_id": "openai/gpt-5.5",
                    },
                ],
            )

        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            BaseAgentRequest(
                message="Test",
                message_id="msg-456",
                chat_configuration_changes=[
                    {
                        "kind": "root_agent",
                        "from_id": "agent-old",
                        "to_id": "agent-new",
                        "from_reasoning_effort": "low",
                        "to_reasoning_effort": "high",
                    },
                ],
            )

        with pytest.raises(ValidationError, match="must change model or reasoning effort"):
            BaseAgentRequest(
                message="Test",
                message_id="msg-456",
                chat_configuration_changes=[
                    {
                        "kind": "model",
                        "from_id": "openai/gpt-5.5",
                        "to_id": "openai/gpt-5.5",
                        "from_reasoning_effort": "low",
                        "to_reasoning_effort": "low",
                    },
                ],
            )

        with pytest.raises(ValidationError, match="Unsupported model 'openai/not-real'"):
            BaseAgentRequest(
                message="Test",
                message_id="msg-456",
                chat_configuration_changes=[
                    {
                        "kind": "model",
                        "from_id": "openai/not-real",
                        "to_id": "openai/gpt-5.5",
                        "from_reasoning_effort": "low",
                        "to_reasoning_effort": "low",
                    }
                ],
            )

        with pytest.raises(ValueError, match="Unsupported model 'null'"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                model="null",
            )

    def test_legacy_model_routing_fields_rejected(self):
        with pytest.raises(ValidationError, match="model_.*preset"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                **{"model_" + "preset": "transcript_summary"},
            )

        with pytest.raises(ValidationError, match="model_.*use_case"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                **{"model_" + "use_case": "transcript_summary"},
            )

    def test_tool_generation_model_is_supported_model(self):
        request = ToolGenerationRequest(specification="Build a calculator", model="openai/gpt-5.4-mini")
        assert request.model == "openai/gpt-5.4-mini"

        with pytest.raises(ValueError, match="Unsupported model"):
            ToolGenerationRequest(specification="Build a calculator", model="gpt-4.1")

    def test_agent_config_llm_config_model_is_supported_model(self):
        request = AgentConfigUpdate(llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.7})
        assert request.llm_config == {"model": "openai/gpt-5.4-mini", "temperature": 0.7}

        with pytest.raises(ValueError, match="leading or trailing whitespace"):
            AgentConfigUpdate(llm_config={"model": " openai/gpt-5.4-mini ", "temperature": 0.7})

        with pytest.raises(ValueError, match="Unsupported llm_config.model 'null'"):
            AgentConfigUpdate(llm_config={"model": "null"})

        with pytest.raises(ValueError, match="llm_config.model is required"):
            AgentConfigUpdate(llm_config={"model": None})

    @pytest.mark.parametrize(
        "field_name",
        [
            "description",
            "icon",
            "icon_type",
            "icon_color",
            "llm_config",
            "additional_context",
            "max_turns",
            "voice",
            "style",
            "verbosity",
            "enable_reflection",
            "max_reflection_attempts",
            "tool_ids",
            "kb_ids",
            "skill_ids",
            "artifact_ids",
            "tool_approval_overrides",
        ],
    )
    def test_agent_config_update_rejects_ambiguous_null_fields(self, field_name: str):
        with pytest.raises(ValidationError, match="cannot be null"):
            AgentConfigUpdate(**{field_name: None})

    def test_agent_config_update_openapi_only_advertises_documented_null_resets(self):
        properties = AgentConfigUpdate.model_json_schema()["properties"]

        for field_name in ("prompt_chips", "mention_type_keys"):
            assert "null" in {variant.get("type") for variant in properties[field_name]["anyOf"]}
        for field_name in ("description", "llm_config", "max_turns", "tool_ids", "tool_approval_overrides"):
            assert "anyOf" not in properties[field_name]

    @pytest.mark.parametrize("field_name", ["system_prompt", "custom_instructions"])
    def test_agent_config_update_rejects_legacy_prompt_authority_fields(self, field_name: str):
        with pytest.raises(ValidationError, match=field_name):
            AgentConfigUpdate(**{field_name: "legacy prompt"})

    def test_agent_config_llm_config_max_tokens_round_trips_and_rejects_invalid(self):
        request = AgentConfigUpdate(llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.7, "max_tokens": 2048})
        assert request.llm_config == {"model": "openai/gpt-5.4-mini", "temperature": 0.7, "max_tokens": 2048}

        for invalid in (0, -1, True, "2048"):
            with pytest.raises(ValueError, match="llm_config.max_tokens must be"):
                AgentConfigUpdate(llm_config={"model": "openai/gpt-5.4-mini", "max_tokens": invalid})

    def test_sub_agent_llm_config_model_is_supported_model(self):
        create_request = SubAgentCreateRequest(
            name="Research helper",
            description="Handles research",
            llm_config={"model": "openai/gpt-5.4-mini"},
        )
        update_request = SubAgentUpdateRequest(llm_config={"model": "openai/gpt-5.4-mini"})

        assert create_request.llm_config == {"model": "openai/gpt-5.4-mini"}
        assert update_request.llm_config == {"model": "openai/gpt-5.4-mini"}

        with pytest.raises(ValueError, match="leading or trailing whitespace"):
            SubAgentCreateRequest(
                name="Research helper",
                description="Handles research",
                llm_config={"model": " openai/gpt-5.4-mini "},
            )

        with pytest.raises(ValueError, match="Unsupported llm_config.model 'null'"):
            SubAgentUpdateRequest(llm_config={"model": "null"})

        with pytest.raises(ValueError, match="llm_config.model is required"):
            SubAgentUpdateRequest(llm_config={"model": None})

    def test_image_detail_validation(self):
        """Valid image_detail values accepted; invalid rejected."""
        for detail in ("auto", "low", "high"):
            request = BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                image_detail=detail,
            )
            assert request.image_detail == detail

        with pytest.raises(ValueError, match="image_detail"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                image_detail="invalid",
            )


class TestSupportedModels:
    """Test model validation and supported-model listing."""

    def test_supported_and_unsupported_models(self):
        """Known models return True; unknown models return False."""
        supported_models = get_supported_model_ids()

        assert "openai/gpt-5.5" in supported_models
        assert "openai/gpt-5.4" in supported_models
        assert "openai/gpt-5.4-mini" in supported_models
        assert "gemini/gemini-2.5-flash" in supported_models
        assert "google/gemini-2.5-flash" not in supported_models
        assert len(supported_models) > 0
        assert all(isinstance(m, str) for m in supported_models)

        assert is_supported_model("openai/gpt-5.5") is True
        assert is_supported_model("openai/gpt-5.4") is True
        assert is_supported_model("invalid-model-xyz-123") is False


class TestRequiredFieldValidation:
    """Test that required fields are enforced."""

    def test_missing_required_fields_raises(self):
        """Missing message or message_id raises ValueError. conversation_id is
        an optional continuation token — omitting it starts a new thread."""
        with pytest.raises(ValueError):
            BaseAgentRequest(conversation_id="conv-123", message_id="msg-456")

        with pytest.raises(ValueError):
            BaseAgentRequest(message="Test")

        # conversation_id may be omitted; the server assigns a fresh id.
        request = BaseAgentRequest(message="Test", message_id="msg-456")
        assert request.conversation_id is None

    def test_blank_message_without_context_raises(self):
        with pytest.raises(ValidationError, match="message.*cannot be empty"):
            BaseAgentRequest(message="   \t  \n", message_id="msg-456")

    def test_attachment_only_message_is_allowed(self):
        request = BaseAgentRequest(
            message="   ",
            message_id="msg-456",
            attachment_ids=["file-123"],
        )

        assert request.message == ""
        assert request.attachment_ids == ["file-123"]


class TestContextInputBounds:
    """Regression coverage for request-controlled context fan-out limits."""

    def test_id_lists_are_bounded(self):
        with pytest.raises(ValidationError, match="knowledge_bases"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                knowledge_bases=[f"kb-{i}" for i in range(REQUEST_ID_LIST_MAX_ITEMS + 1)],
            )

    def test_attachment_ids_keep_default_cap(self):
        with pytest.raises(ValidationError, match="attachment_ids"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                attachment_ids=[f"att-{i}" for i in range(REQUEST_ID_LIST_MAX_ITEMS + 1)],
            )

    def test_selected_tools_accepts_main_agent_surface(self):
        request = BaseAgentRequest(
            message="Test",
            conversation_id="conv-123",
            message_id="msg-456",
            selected_tools=[f"tool-{i}" for i in range(57)],
        )
        assert request.selected_tools is not None
        assert len(request.selected_tools) == 57

    def test_selected_tools_preserves_omitted_empty_and_non_empty_states(self):
        common = {
            "message": "Test",
            "conversation_id": "conv-123",
            "message_id": "msg-456",
        }

        assert BaseAgentRequest(**common).selected_tools is None
        assert BaseAgentRequest(**common, selected_tools=[]).selected_tools == []
        assert BaseAgentRequest(**common, selected_tools=["search_web"]).selected_tools == ["search_web"]

        assert AgentRequestOptions().selected_tools is None
        assert AgentRequestOptions(selected_tools=[]).selected_tools == []
        assert AgentRequestOptions(selected_tools=["search_web"]).selected_tools == ["search_web"]

    def test_selected_tools_rejects_duplicate_entries_at_both_request_boundaries(self):
        with pytest.raises(ValidationError, match="duplicate value 'search_web'"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                selected_tools=["search_web", "search_web"],
            )

        with pytest.raises(ValidationError, match="duplicate value 'search_web'"):
            AgentRequestOptions(selected_tools=["search_web", "search_web"])

    def test_selected_tools_schema_exposes_the_canonical_three_state_contract(self):
        chat_schema = BaseAgentRequest.model_json_schema()["properties"]["selected_tools"]
        workflow_schema = AgentRequestOptions.model_json_schema(by_alias=True)["properties"]["selectedTools"]

        assert chat_schema["description"] == SELECTED_TOOLS_FIELD_DESCRIPTION
        assert workflow_schema["description"] == SELECTED_TOOLS_FIELD_DESCRIPTION

    def test_id_lists_reject_values_that_would_need_repair(self):
        with pytest.raises(ValidationError, match="selected_tools"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                selected_tools=[" tool-1 "],
            )

    def test_id_lists_reject_duplicate_values(self):
        with pytest.raises(ValidationError, match="duplicate value 'file-1'"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                attachment_ids=["file-1", "file-1"],
            )

    def test_client_ids_reject_values_that_would_need_repair(self):
        with pytest.raises(ValidationError, match="message_id"):
            BaseAgentRequest(message="Test", conversation_id="conv-123", message_id=" msg-456 ")

        with pytest.raises(ValidationError, match="conversation_id"):
            BaseAgentRequest(message="Test", conversation_id=" conv-123 ", message_id="msg-456")

    def test_selected_tools_are_bounded_at_higher_cap(self):
        with pytest.raises(ValidationError, match="selected_tools"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                selected_tools=[f"tool-{i}" for i in range(AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS + 1)],
            )

    def test_context_refs_are_bounded(self):
        with pytest.raises(ValidationError, match="context_refs"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                context_refs=[
                    {"ref_system": "crm", "ref_type": "account", "ref_id": f"acct-{i}"}
                    for i in range(CONTEXT_REFS_MAX_ITEMS + 1)
                ],
            )

    def test_context_ref_field_values_are_bounded(self):
        with pytest.raises(ValidationError, match="context_refs"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                context_refs=[{"ref_system": "crm", "ref_type": "account", "ref_id": "x" * 300}],
            )

    def test_session_context_strings_are_bounded(self):
        with pytest.raises(ValidationError, match="session_context"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                session_context={
                    "page": {"page_id": "accounts", "llm_context": "x" * (SESSION_CONTEXT_MAX_STRING_CHARS + 1)}
                },
            )

    def test_session_context_rejects_keys_that_would_need_repair(self):
        with pytest.raises(ValidationError, match="session_context"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                session_context={" page ": {"page_id": "accounts"}},
            )

    def test_tool_call_request_rejects_repaired_ids_and_json_keys(self):
        with pytest.raises(ValidationError, match="message_id"):
            ToolCallRequest(arguments={}, message_id=" msg-1 ")

        with pytest.raises(ValidationError, match="arguments"):
            ToolCallRequest(arguments={" query ": "renewals"})

    def test_reflection_capability_request_rejects_repaired_call_id(self):
        with pytest.raises(ValidationError, match="call_id"):
            ReflectionCapabilityRequest(
                original_query="refund policy",
                response="The policy is...",
                call_id=" call-1 ",
            )

    def test_reflection_capability_request_rejects_repaired_conversation_id(self):
        with pytest.raises(ValidationError, match="conversation_id"):
            ReflectionCapabilityRequest(
                original_query="refund policy",
                response="The policy is...",
                conversation_id=" conv-1 ",
            )

    def test_reflection_capability_request_rejects_empty_required_text(self):
        with pytest.raises(ValidationError, match="response"):
            ReflectionCapabilityRequest(original_query="refund policy", response="")

    def test_system_prompt_preview_uses_same_context_bounds(self):
        with pytest.raises(ValidationError, match="knowledge_bases"):
            SystemPromptPreviewRequest(
                knowledge_bases=[f"kb-{i}" for i in range(REQUEST_ID_LIST_MAX_ITEMS + 1)],
            )

        with pytest.raises(ValidationError, match="context_refs"):
            SystemPromptPreviewRequest(
                context_refs=[
                    {"ref_system": "crm", "ref_type": "account", "ref_id": f"acct-{i}"}
                    for i in range(CONTEXT_REFS_MAX_ITEMS + 1)
                ],
            )

        with pytest.raises(ValidationError, match="session_context"):
            SystemPromptPreviewRequest(
                session_context={
                    "page": {"page_id": "accounts", "llm_context": "x" * (SESSION_CONTEXT_MAX_STRING_CHARS + 1)}
                },
            )

        with pytest.raises(ValidationError, match="session_context"):
            SystemPromptPreviewRequest(session_context={" page ": {"page_id": "accounts"}})


class TestToolInfoSerialization:
    """Regression tests for management endpoint tool metadata serialization."""

    @pytest.mark.asyncio
    async def test_build_tool_info_handles_tools_without_get_examples(self):
        """Tools without get_examples() must still serialize without raising."""
        tool = Tool(name="sample_tool", description="Sample tool", func=lambda: {"ok": True})

        class _DummyToolManager:
            @staticmethod
            def get_effective_approval_config(_name: str):
                return None

        class _DummyAgent:
            name = "DummyAgent"
            tool_manager = _DummyToolManager()

        info = await _build_tool_info(tool, _DummyAgent(), "agent-123")

        assert info.name == "sample_tool"
        assert info.display_name == "Sample Tool"
        assert info.examples == []
        assert [(agent.id, agent.name) for agent in info.agents] == [("agent-123", "DummyAgent")]

    @pytest.mark.asyncio
    async def test_build_tool_info_exposes_parameter_type_hints(self):
        def sample_tool(account_id: str, filters: dict[str, Any]) -> dict[str, Any]:
            return {"account_id": account_id, "filters": filters}

        tool = Tool(name="sample_tool", description="Sample tool", func=sample_tool)

        class _DummyToolManager:
            @staticmethod
            def get_effective_approval_config(_name: str):
                return None

        class _DummyAgent:
            name = "DummyAgent"
            tool_manager = _DummyToolManager()

        info = await _build_tool_info(tool, _DummyAgent(), "agent-123")

        assert info.parameter_type_hints == {
            "account_id": "str",
            "filters": "dict[str, Any]",
        }

    @pytest.mark.asyncio
    async def test_build_tool_info_rejects_malformed_parameter_type_hints(self):
        tool = Tool(name="sample_tool", description="Sample tool", func=lambda account_id: {"ok": account_id})
        tool.__dict__["parameter_type_hints"] = {"account_id": object()}

        class _DummyToolManager:
            @staticmethod
            def get_effective_approval_config(_name: str):
                return None

        class _DummyAgent:
            name = "DummyAgent"
            tool_manager = _DummyToolManager()

        with pytest.raises(HTTPException) as exc_info:
            await _build_tool_info(tool, _DummyAgent(), "agent-123")

        assert exc_info.value.status_code == 500
        assert "tool.parameter_type_hints" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_build_tool_info_handles_subagent_like_tool_with_tool_only_metadata_missing(self):
        """Entries in the unified tool registry that lack tool-only attributes
        (e.g. a SubAgent-shaped stand-in) must still serialize — ToolInfo.tags
        is a required list. Regression for #373: Pydantic previously failed
        with ``Input should be a valid list, input_value=None`` when a
        SubAgent landed here because SubAgent used to declare ``tags = None``
        as a class-level placeholder. SubAgent now initializes ``self.tags``
        to [] in __init__; this test additionally guards the
        ``_build_tool_info`` fallback for any Executable that omits ``tags``,
        ``auth``, or ``supports_async``.
        """

        class _SubAgentLike:
            id = "sa-1"
            name = "sub_agent_like"
            label = None
            description = None
            input_schema_openai: dict = {"type": "object", "properties": {}}
            group = None
            icon = None
            icon_variant = None
            icon_color = None
            animation_type = None
            role = ExecutionType.SUB_AGENT
            # ``tags``, ``auth``, and ``supports_async`` intentionally omitted:
            # ``_build_tool_info`` must supply ToolInfo-compatible defaults.

        class _DummyToolManager:
            @staticmethod
            def get_effective_approval_config(_name: str):
                return None

        class _DummyAgent:
            name = "DummyAgent"
            tool_manager = _DummyToolManager()

        info = await _build_tool_info(_SubAgentLike(), _DummyAgent(), "agent-123")

        assert info.name == "sub_agent_like"
        assert info.tags == []
        assert info.auth is None
        assert info.supports_async is False
        assert info.source == "system"
        assert [(agent.id, agent.name) for agent in info.agents] == [("agent-123", "DummyAgent")]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
