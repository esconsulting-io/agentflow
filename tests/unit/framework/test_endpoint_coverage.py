"""
Unit tests for app/endpoints/ request validation.

Focuses on real validation behavior: rejected fields, model override
validation, and required field enforcement.
"""

import asyncio
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
import uuid

from pydantic import ValidationError
import pytest

from agentflow_core.agent_request_options import (
    AGENT_REQUEST_SELECTED_TOOLS_MAX_ITEMS,
    SELECTED_TOOLS_FIELD_DESCRIPTION,
)
import agentflow_core.app.agent_start_service as execution_endpoint
from agentflow_core.app.agent_start_service import _record_agent_run_dispatch_latency, apply_agent_defaults
from agentflow_core.app.endpoints.agents import AgentCreateRequest, AgentUpdateRequest
import agentflow_core.app.endpoints.chat_preparation as chat_preparation_endpoint
import agentflow_core.app.endpoints.chat_preparation_progress as preparation_progress
from agentflow_core.app.endpoints.shared import (
    CONTEXT_REFS_MAX_ITEMS,
    REQUEST_ID_LIST_MAX_ITEMS,
    SESSION_CONTEXT_MAX_STRING_CHARS,
    BaseAgentRequest,
    ModelChatConfigurationChangeRequest,
    SubAgentCallRequest,
    SystemPromptPreviewRequest,
    ToolCallRequest,
)
from agentflow_core.execution.scoped_runtime import effective_memory_policy
from agentflow_core.execution_contract import NON_INTERACTIVE_ORIGIN_TYPE_FILTER
from agentflow_core.llm.model_registry import (
    get_supported_model_ids,
    is_supported_model,
)
from agentflow_core.memory.auto_recall import (
    AutoRecallOutcome,
    auto_recall_archival_memory,
    auto_recall_conversations,
)
from agentflow_core.memory.recall import ArchivalRecall, MemoryRecallMatch
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.settings.reader import DEFAULT_SETTINGS
from agentflow_core.utils.settings_merge import merge_settings_objects
from tests.fixtures.prompt_blocks import prompt_block_row

TEST_ATTACHMENT_ID = "11111111-1111-4111-8111-111111111111"


def _user_settings(overrides: dict[str, Any]) -> dict[str, Any]:
    return merge_settings_objects(DEFAULT_SETTINGS, overrides)


def _archival_match(content: str) -> MemoryRecallMatch:
    return MemoryRecallMatch(
        id="memory-1",
        content=content,
        source_conversation_id=None,
        scope="user",
        agent_id=None,
        kind="archival",
        score=1.0,
        updated_at=datetime(2026, 1, 1),
    )


class TestRemovedFieldsRejected:
    """Verify that removed fields raise ValidationError."""

    def test_conversation_history_rejected_on_all_request_types(self):
        """conversation_history is removed from all request models."""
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

    def test_sub_agent_request_rejects_response_variants(self):
        """A sub-agent call returns one result, so variants have nowhere to go."""
        with pytest.raises(ValidationError, match="response_variants"):
            SubAgentCallRequest(
                message="Run sub-agent",
                conversation_id="conv-123",
                message_id="msg-456",
                response_variants=[{"model": "openai/gpt-5.5"}, {"model": "anthropic/claude-opus-4-8"}],
            )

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

    def test_chat_request_uses_agent_memory_policy_without_model_defaults(self):
        request = BaseAgentRequest(
            message="Test message",
            conversation_id="conv-123",
            message_id="msg-456",
        )
        agent_policy = MemoryPolicy(archival_auto_recall=True)
        agent = SimpleNamespace(config=SimpleNamespace(memory_policy=agent_policy))

        apply_agent_defaults(
            request,
            _user_settings({}),
            agent,
        )

        assert request.memory_policy == agent_policy
        assert request.model is None
        assert request.reasoning_summary is None

    def test_memory_master_switch_disables_explicit_request_policy(self):
        policy = effective_memory_policy(
            MemoryPolicy(archival_auto_recall=True),
            MemoryPolicy(
                archival_auto_recall=True,
                conversation_auto_recall=True,
                include_user_core=True,
                include_agent_core=True,
            ),
            None,
            memory_enabled=False,
        )

        assert policy == MemoryPolicy(
            archival_auto_recall=False,
            conversation_auto_recall=False,
            include_user_core=False,
            include_agent_core=False,
        )

    def test_chat_preparation_timing_emits_bounded_histogram(self, monkeypatch):
        histogram_calls: list[tuple[str, float, list[str] | None]] = []

        def record_histogram(metric: str, value: float, tags: list[str] | None = None) -> None:
            histogram_calls.append((metric, value, tags))

        monkeypatch.setattr(preparation_progress, "safe_histogram", record_histogram)

        preparation_progress._emit_preparation_timing("persist_user_message", 12.3, surface="direct_sub_agent")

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
        from agentflow_core.execution.runtime_context import RuntimeContext

        request_context = RuntimeContext(
            memory_enabled=True,
            preparation_timings_ms={
                "endpoint_preflight": 100.0,
                "total": 125.0,
            },
        )

        dispatch_ms = _record_agent_run_dispatch_latency(request_context, request_started_at=1000.0)

        assert dispatch_ms == 250.0
        assert request_context.latency_timings_ms == {
            "request_to_agent_run": 250.0,
            "prep_to_agent_run": 25.0,
        }

    async def test_prompt_block_source_timeout_preserves_preloaded_db_rows(self, monkeypatch):
        """A dynamic block timeout must not drop already-loaded DB static blocks."""
        db_rows = [
            prompt_block_row("dynamic_override", type="dynamic", agents=["OtherAgent"], available=False),
            prompt_block_row("static_other", agents=["OtherAgent"]),
            prompt_block_row("static_agent", agents=["Agent"]),
            prompt_block_row("disabled_static_agent", agents=["Agent"], available=False),
        ]
        agent = SimpleNamespace(name="Agent", _db_agent_id="agent-db-id", role="agent")

        async def _never_finishes(*_args, **_kwargs):
            await asyncio.Event().wait()

        monkeypatch.setattr(chat_preparation_endpoint, "build_registered_prompt_blocks", _never_finishes)
        monkeypatch.setattr(chat_preparation_endpoint, "GATHER_TIMEOUT_CONTEXT_BLOCKS", 0.001)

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

    async def test_auto_recall_archival_memory_uses_auto_policy(self, monkeypatch):
        match = _archival_match("Acme deadline is May 12.")
        recall_archival_mock = AsyncMock(return_value=ArchivalRecall(matches=[match], search="hybrid"))
        monkeypatch.setattr("agentflow_core.memory.auto_recall.recall_archival_matches", recall_archival_mock)

        result = await auto_recall_archival_memory(
            memory_policy=MemoryPolicy(archival_auto_recall=True, archival_limit=3, min_score=0.25),
            user_id="auth0|user",
            message="What about Acme?",
            agent_id="agent-123",
            timeout_sec=1.0,
            label="test archival_recall",
        )

        assert result == AutoRecallOutcome((match,))
        recall_archival_mock.assert_awaited_once_with(
            "auth0|user",
            "What about Acme?",
            agent_id="agent-123",
            limit=3,
            min_score=0.25,
        )

    async def test_auto_recall_archival_memory_empty_query_recalls_nothing(self, monkeypatch):
        """Whitespace turns must not trigger archival recall's view-all empty-query mode."""
        recall_archival_mock = AsyncMock(return_value=[_archival_match("unrelated stored memory")])
        monkeypatch.setattr("agentflow_core.memory.auto_recall.recall_archival_matches", recall_archival_mock)

        result = await auto_recall_archival_memory(
            memory_policy=MemoryPolicy(archival_auto_recall=True),
            user_id="auth0|user",
            message="   \t  \n",
            agent_id="agent-123",
            timeout_sec=1.0,
        )

        assert result == AutoRecallOutcome(())
        recall_archival_mock.assert_not_awaited()

    async def test_auto_recall_conversations_uses_auto_policy(self, monkeypatch):
        """Happy path: opted-in policy threads through to the FTS search.

        FTS is asked for ``conversation_limit + overfetch_buffer`` candidates
        so the downstream renderer can still hit the requested section count
        when a few matches fail ``_rebuild_llm_history_from_parts``.
        """
        from agentflow_core.memory.auto_recall import (
            CONVERSATION_RECALL_OVERFETCH_BUFFER,
        )

        match_sentinel = object()
        search_mock = AsyncMock(return_value=[match_sentinel])
        monkeypatch.setattr(
            "agentflow_core.conversations.recall.search_conversations_for_recall",
            search_mock,
        )

        result = await auto_recall_conversations(
            memory_policy=MemoryPolicy(
                conversation_auto_recall=True,
                conversation_limit=2,
                min_score=0.20,
            ),
            user_id="auth0|user",
            agent_id="agent-123",
            query="When does Acme renewal close?",
            exclude_conversation_id="conv-current",
            timeout_sec=1.0,
        )

        assert result == AutoRecallOutcome((match_sentinel,))
        search_mock.assert_awaited_once()
        _, kwargs = search_mock.call_args
        assert kwargs["user_id"] == "auth0|user"
        assert kwargs["agent_id"] == "agent-123"
        assert kwargs["limit"] == 2 + CONVERSATION_RECALL_OVERFETCH_BUFFER
        assert kwargs["exclude_origin_type"] == f"{NON_INTERACTIVE_ORIGIN_TYPE_FILTER},experiment"
        assert kwargs["exclude_conversation_id"] == "conv-current"

    async def test_auto_recall_conversations_empty_query_recalls_nothing(self, monkeypatch):
        """Whitespace queries can't produce useful FTS matches — short-circuit early."""
        search_mock = AsyncMock(return_value=[object()])
        monkeypatch.setattr(
            "agentflow_core.conversations.recall.search_conversations_for_recall",
            search_mock,
        )

        result = await auto_recall_conversations(
            memory_policy=MemoryPolicy(conversation_auto_recall=True),
            user_id="auth0|user",
            agent_id="agent-123",
            query="   \t  \n",
        )

        assert result == AutoRecallOutcome(())
        search_mock.assert_not_awaited()

    async def test_auto_recall_without_a_user_issues_no_query(self, monkeypatch):
        """Fails when a run with no user reaches the memory or conversation store, where ``owner_user_id`` would be
        matched against NULL instead of refusing the recall."""
        recall_archival_mock = AsyncMock(return_value=ArchivalRecall(matches=[], search="hybrid"))
        search_mock = AsyncMock(return_value=[object()])
        monkeypatch.setattr("agentflow_core.memory.auto_recall.recall_archival_matches", recall_archival_mock)
        monkeypatch.setattr(
            "agentflow_core.conversations.recall.search_conversations_for_recall",
            search_mock,
        )
        policy = MemoryPolicy(archival_auto_recall=True, conversation_auto_recall=True)

        archival = await auto_recall_archival_memory(
            memory_policy=policy, user_id=None, message="What about Acme?", agent_id="agent-123"
        )
        conversations = await auto_recall_conversations(
            memory_policy=policy, user_id=None, agent_id="agent-123", query="What about Acme?"
        )

        assert archival == AutoRecallOutcome(())
        assert conversations == AutoRecallOutcome(())
        recall_archival_mock.assert_not_awaited()
        search_mock.assert_not_awaited()

    async def test_auto_recall_conversations_swallows_exceptions(self, monkeypatch):
        """A failed FTS search is logged (redacted) and reported as a failed outcome, never raised."""
        search_mock = AsyncMock(side_effect=RuntimeError("password=supersecret"))
        warning_mock = MagicMock()
        monkeypatch.setattr(
            "agentflow_core.conversations.recall.search_conversations_for_recall",
            search_mock,
        )
        monkeypatch.setattr("agentflow_core.memory.auto_recall.logger.warning", warning_mock)

        result = await auto_recall_conversations(
            memory_policy=MemoryPolicy(conversation_auto_recall=True),
            user_id="auth0|user",
            agent_id="agent-123",
            query="anything",
        )

        assert result == AutoRecallOutcome((), failure="failed")
        assert warning_mock.call_args.kwargs["data"]["error"] == "password=[REDACTED]"

    async def test_auto_recall_conversations_propagates_cancellation(self, monkeypatch):
        from agentflow_core.cancellation import OperationCancelled

        search_mock = AsyncMock(side_effect=OperationCancelled("call-1"))
        monkeypatch.setattr(
            "agentflow_core.conversations.recall.search_conversations_for_recall",
            search_mock,
        )

        with pytest.raises(OperationCancelled):
            await auto_recall_conversations(
                memory_policy=MemoryPolicy(conversation_auto_recall=True),
                user_id="auth0|user",
                agent_id="agent-123",
                query="anything",
            )

    async def test_auto_recall_conversations_times_out(self, monkeypatch):
        import asyncio

        async def _hang(*_args, **_kwargs):
            await asyncio.Event().wait()

        monkeypatch.setattr(
            "agentflow_core.conversations.recall.search_conversations_for_recall",
            _hang,
        )

        result = await auto_recall_conversations(
            memory_policy=MemoryPolicy(conversation_auto_recall=True),
            user_id="auth0|user",
            agent_id="agent-123",
            query="anything",
            timeout_sec=0.05,
        )

        assert result == AutoRecallOutcome((), failure="timed_out")


class TestModelOverrideValidation:
    """Test model override and image_detail validation."""

    def test_model_fields_advertise_supported_model_enum(self):
        """Public request schemas should expose the same model allowlist they validate."""
        for request_model in (BaseAgentRequest, SystemPromptPreviewRequest):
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
                    "from_reasoning": {"mode": "effort", "effort": "low"},
                    "to_reasoning": {"mode": "effort", "effort": "low"},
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
                        "from_reasoning": {"mode": "effort", "effort": "low"},
                        "to_reasoning": {"mode": "effort", "effort": "low"},
                    },
                    {
                        "kind": "model",
                        "from_id": "openai/gpt-5.4-mini",
                        "to_id": "openai/gpt-5.5",
                        "from_reasoning": {"mode": "effort", "effort": "low"},
                        "to_reasoning": {"mode": "effort", "effort": "low"},
                    },
                ],
            )

        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            BaseAgentRequest(
                message="Test",
                message_id="msg-456",
                chat_configuration_changes=[
                    {
                        "kind": "model",
                        "from_id": "openai/gpt-5.5",
                        "to_id": "openai/gpt-5.5",
                        "from_reasoning_effort": "low",
                        "to_reasoning_effort": "high",
                    },
                ],
            )

        request_without_explicit_reasoning = BaseAgentRequest(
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
        change = (request_without_explicit_reasoning.chat_configuration_changes or [])[0]
        assert isinstance(change, ModelChatConfigurationChangeRequest)
        assert change.resolved_from_reasoning.mode == "omitted"
        assert change.resolved_to_reasoning.mode == "omitted"

        # Half of a shape is not a shape.
        with pytest.raises(ValidationError, match="complete from/to reasoning pair"):
            BaseAgentRequest(
                message="Test",
                message_id="msg-456",
                chat_configuration_changes=[
                    {
                        "kind": "model",
                        "from_id": "openai/gpt-5.4",
                        "to_id": "openai/gpt-5.5",
                        "from_reasoning": {"mode": "effort", "effort": "low"},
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
                        "from_reasoning": {"mode": "effort", "effort": "low"},
                        "to_reasoning": {"mode": "effort", "effort": "low"},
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
                        "from_reasoning": {"mode": "effort", "effort": "low"},
                        "to_reasoning": {"mode": "effort", "effort": "low"},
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

    def test_agent_config_llm_config_model_is_supported_model(self):
        request = AgentUpdateRequest(llm_config={"model": "openai/gpt-5.4-mini"})
        assert request.llm_config == {"model": "openai/gpt-5.4-mini"}

        with pytest.raises(ValueError, match="leading or trailing whitespace"):
            AgentUpdateRequest(llm_config={"model": " openai/gpt-5.4-mini "})

        with pytest.raises(ValueError, match="Unsupported llm_config.model 'null'"):
            AgentUpdateRequest(llm_config={"model": "null"})

        assert AgentUpdateRequest(llm_config={"model": None}).llm_config == {"model": None}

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
        ],
    )
    def test_agent_config_update_rejects_ambiguous_null_fields(self, field_name: str):
        with pytest.raises(ValidationError, match="cannot be null"):
            AgentUpdateRequest(**{field_name: None})

    def test_agent_config_update_openapi_only_advertises_documented_null_resets(self):
        properties = AgentUpdateRequest.model_json_schema()["properties"]

        assert "null" in {variant.get("type") for variant in properties["prompt_chips"]["anyOf"]}
        for field_name in ("available", "description", "llm_config", "max_turns"):
            assert "anyOf" not in properties[field_name]

    @pytest.mark.parametrize(
        "field_name", ["enable_reflection", "max_reflection_attempts", "reflection_model", "reflection_criteria"]
    )
    @pytest.mark.parametrize("request_type", [AgentCreateRequest, AgentUpdateRequest])
    def test_agent_requests_reject_retired_reflection_fields(self, request_type, field_name: str):
        with pytest.raises(ValidationError, match=field_name):
            request_type(**({"name": "Reviewer"} if request_type is AgentCreateRequest else {}), **{field_name: None})

    @pytest.mark.parametrize("field_name", ["system_prompt", "custom_instructions"])
    def test_agent_config_update_rejects_legacy_prompt_authority_fields(self, field_name: str):
        with pytest.raises(ValidationError, match=field_name):
            AgentUpdateRequest(**{field_name: "legacy prompt"})

    def test_agent_config_llm_config_max_tokens_round_trips_and_rejects_invalid(self):
        request = AgentUpdateRequest(llm_config={"model": "openai/gpt-5.4-mini", "max_tokens": 2048})
        assert request.llm_config == {"model": "openai/gpt-5.4-mini", "max_tokens": 2048}

        for invalid in (0, -1, True, "2048"):
            with pytest.raises(ValueError, match="llm_config.max_tokens must be"):
                AgentUpdateRequest(llm_config={"model": "openai/gpt-5.4-mini", "max_tokens": invalid})

    @pytest.mark.parametrize("request_type", [AgentUpdateRequest])
    def test_agent_llm_config_preserves_explicit_setting_resets(self, request_type):
        request = request_type(llm_config={"reasoning": None, "response_format": None})
        assert request.llm_config == {"reasoning": None, "response_format": None}

    def test_sub_agent_llm_config_model_is_supported_model(self):
        create_request = AgentCreateRequest(
            name="Research helper",
            description="Handles research",
            llm_config={"model": "openai/gpt-5.4-mini"},
        )
        update_request = AgentUpdateRequest(llm_config={"model": "openai/gpt-5.4-mini"})

        assert create_request.llm_config == {"model": "openai/gpt-5.4-mini"}
        assert update_request.llm_config == {"model": "openai/gpt-5.4-mini"}

        with pytest.raises(ValueError, match="leading or trailing whitespace"):
            AgentCreateRequest(
                name="Research helper",
                description="Handles research",
                llm_config={"model": " openai/gpt-5.4-mini "},
            )

        with pytest.raises(ValueError, match="Unsupported llm_config.model 'null'"):
            AgentUpdateRequest(llm_config={"model": "null"})

        assert AgentUpdateRequest(llm_config={"model": None}).llm_config == {"model": None}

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
        assert "gemini/gemini-3.5-flash-lite" in supported_models
        assert "google/gemini-3.5-flash-lite" not in supported_models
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
            attachment_ids=[TEST_ATTACHMENT_ID],
        )

        assert request.message == ""
        assert request.attachment_ids == [TEST_ATTACHMENT_ID]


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

    def test_attachment_ids_use_the_user_visible_per_message_cap(self):
        with pytest.raises(ValidationError, match="attachment_ids"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                attachment_ids=[str(uuid.uuid5(uuid.NAMESPACE_URL, f"attachment-{i}")) for i in range(26)],
            )

        request = BaseAgentRequest(
            message="Test",
            conversation_id="conv-123",
            message_id="msg-456",
            attachment_ids=[str(uuid.uuid5(uuid.NAMESPACE_URL, f"attachment-{i}")) for i in range(25)],
        )
        assert len(request.attachment_ids or []) == 25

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
        assert BaseAgentRequest(**common, selected_tools=["search_web", "read_file"]).selected_tools == [
            "search_web",
            "read_file",
        ]

    def test_selected_tools_rejects_duplicate_entries(self):
        with pytest.raises(ValidationError, match="duplicate value 'search_web'"):
            BaseAgentRequest(
                message="Test",
                conversation_id="conv-123",
                message_id="msg-456",
                selected_tools=["search_web", "search_web"],
            )

    def test_selected_tools_schema_exposes_the_canonical_three_state_contract(self):
        chat_schema = BaseAgentRequest.model_json_schema()["properties"]["selected_tools"]

        assert chat_schema["description"] == SELECTED_TOOLS_FIELD_DESCRIPTION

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
