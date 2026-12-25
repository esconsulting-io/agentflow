from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

import pytest
from sqlalchemy.exc import SQLAlchemyError

from agentflow_core.agent_catalog import shared_registry
from agentflow_core.agent_catalog.shared_registry import set_agent_registry
from agentflow_core.agent_registry_errors import AgentRegistryUnavailable
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.batch.async_job_payloads import BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.context.tool_context import clear_context as clear_tool_context, get_auth_principal
from agentflow_core.database.connection import get_current_tenant, set_current_tenant
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.models.executable import Event, EventType
from agentflow_core.observability.usage_context import get_agent_name
from agentflow_core.tools.runtime_context import ToolRuntimeSnapshot
from agentflow_core.utils.principal_ref import PrincipalRef
import agentflow_core.workers.agent_jobs as processor_module
from agentflow_core.workers.agent_jobs import (
    _load_async_job_parent_agent,
    process_artifact_goal_follow_up_job,
    process_async_job,
)
from agentflow_core.workers.background_execution import _consume_background_runner_events
from tests.fixtures.batch_jobs import make_batch_job_ownership
from tests.fixtures.internal_proxy import configure_test_internal_proxy
from tests.fixtures.internal_wake_jobs import internal_wake_backend  # noqa: F401

_process_async_job = process_async_job


async def _process_unrestricted_async_job(*args, **kwargs):
    """Represent a newly queued job whose authenticated scope is unrestricted."""
    kwargs["request_payload"] = {
        "model_policy_overlay": None,
        "budget_context": tenant_budget_context("tenant_a").model_dump(mode="json", by_alias=True),
        "runtime_scope_snapshot": None,
        **kwargs["request_payload"],
    }
    return await _process_async_job(*args, **kwargs)


_USER_123 = PrincipalRef(
    provider="auth0", issuer="https://tenant.auth0.test", subject="auth0|user_123", kind="human"
).user_id
_USER_456 = PrincipalRef(
    provider="auth0", issuer="https://tenant.auth0.test", subject="auth0|user_456", kind="human"
).user_id


class _FakeToolManager:
    def __init__(self, tool_by_name: dict[str, object], approval_overrides: dict[str, object] | None = None) -> None:
        self._tool_by_name = tool_by_name
        self._approval_overrides = approval_overrides or {}

    def get_tool(self, name: str):
        return self._tool_by_name.get(name)

    def has_approval_override(self, name: str) -> bool:
        return name in self._approval_overrides

    def get_approval_override(self, name: str):
        return self._approval_overrides.get(name)

    def get_locked_arguments(self, name: str) -> dict:
        return {}


class _FakeAgent:
    def __init__(
        self,
        *,
        name: str,
        tools: dict[str, object],
        sub_agents: dict[str, object],
        approval_overrides: dict[str, object] | None = None,
    ) -> None:
        # Sub-agents are stored in the same tool_manager as tools, discriminated
        # by role — this matches how the real Agent works after W2.1.
        combined = {**tools, **sub_agents}
        self.name = name
        self.tool_manager = _FakeToolManager(combined, approval_overrides=approval_overrides)


class _FakeRegistry:
    def __init__(self, agent: object | None) -> None:
        self.agent = agent
        self.agent_ids: list[str] = []

    async def get_agent_by_id(self, agent_id: str) -> object | None:
        self.agent_ids.append(agent_id)
        return self.agent


class _UnavailableRegistry:
    def __init__(self) -> None:
        self.agent_ids: list[str] = []

    async def get_agent_by_id(self, agent_id: str) -> None:
        self.agent_ids.append(agent_id)
        raise AgentRegistryUnavailable(
            "registry offline",
            operation="get_agent_by_id",
            agent_id=agent_id,
        )


class _BrokenRegistry:
    def __init__(self) -> None:
        self.agent_ids: list[str] = []

    async def get_agent_by_id(self, agent_id: str) -> None:
        self.agent_ids.append(agent_id)
        raise RuntimeError("registry exploded")


class _MissingRegistry:
    def __init__(self) -> None:
        self.agent_ids: list[str] = []

    async def get_agent_by_id(self, agent_id: str) -> None:
        self.agent_ids.append(agent_id)
        return None


def _tool_entry() -> object:
    """Fake tool entry — anything with role=TOOL."""
    return SimpleNamespace(role=ExecutionType.TOOL, auth="service", supports_async=True)


def _sub_agent_entry() -> object:
    """Fake sub-agent entry — anything with role=SUB_AGENT."""
    return SimpleNamespace(role=ExecutionType.SUB_AGENT, approval_config=None)


@pytest.fixture(autouse=True)
def _background_internal_auth(monkeypatch):
    configure_test_internal_proxy(monkeypatch)


@pytest.fixture(autouse=True)
def _unpartitioned_conversation(monkeypatch):
    """Async jobs bind the partition of the conversation that queued them."""
    monkeypatch.setattr(
        processor_module.ConversationService,
        "get_conversation",
        AsyncMock(return_value=SimpleNamespace(agent_id="agent_db_1", scope_partition_key=None, creation_scope=None)),
    )


@pytest.fixture(autouse=True)
def _clear_runtime_context():
    clear_tool_context()
    yield
    clear_tool_context()


@contextmanager
def installed_agent_registry(registry: object, *, tenant: str) -> Iterator[None]:
    """The worker's view at startup: the shared registry installed and the job's tenant bound."""
    previous_tenant = get_current_tenant()
    set_current_tenant(tenant)
    try:
        with shared_registry.agent_registry_slot.override(registry):
            yield
    finally:
        set_current_tenant(previous_tenant)


async def _event_stream(*events: Event):
    for event in events:
        yield event


def test_async_job_agent_registry_uses_initialized_shared_registry(monkeypatch):
    registry = object()
    monkeypatch.delenv("TENANT", raising=False)
    try:
        set_agent_registry(registry)
        set_current_tenant("tenant_a")
        resolved_registry = processor_module._get_async_job_agent_registry()
    finally:
        set_current_tenant(None)
        set_agent_registry(None)

    assert resolved_registry is registry


def test_async_job_agent_registry_requires_current_tenant_context(monkeypatch):
    monkeypatch.setenv("TENANT", "tenant_a")
    set_current_tenant(None)

    with pytest.raises(AgentRegistryUnavailable, match="requires tenant context"):
        processor_module._get_async_job_agent_registry()


async def _heartbeat_until_stopped(**kwargs):
    await kwargs["stop_event"].wait()


@pytest.mark.usefixtures("internal_wake_backend")
async def test_process_artifact_goal_follow_up_job_runs_artifact_action_follow_up():
    from agentflow_core.artifacts.follow_up import ARTIFACT_ACTION_FOLLOW_UP_OPERATION

    payload = {
        "operation": ARTIFACT_ACTION_FOLLOW_UP_OPERATION,
        "conversation_id": "conv_1",
        "artifact_id": "art_1",
        "artifact_type": "draft_email",
        "label": "Email draft",
        "action_name": "email_sent",
        "event_id": "evt_1",
        "artifact_action_part_id": "ctx_action_art_1_email_sent_evt_1",
        "summary": {"recipient": "sam@example.com"},
        "seed_part_id": "msg_art_art_1_email_sent_evt_1",
        "model_policy_overlay": None,
        "budget_context": tenant_budget_context("tenant_a").model_dump(mode="json", by_alias=True),
        "runtime_scope_snapshot": None,
    }

    with (
        patch(
            "agentflow_core.batch.internal_wake_jobs.mark_processing",
            new=AsyncMock(side_effect=make_batch_job_ownership),
        ) as mark_processing_mock,
        patch(
            "agentflow_core.batch.internal_wake_jobs.mark_completed", new=AsyncMock(return_value=True)
        ) as mark_completed_mock,
        patch(
            "agentflow_core.batch.internal_wake_jobs.mark_failed", new=AsyncMock(return_value=True)
        ) as mark_failed_mock,
        patch(
            "agentflow_core.agents.artifact_follow_up.trigger_artifact_action_follow_up", new=AsyncMock()
        ) as trigger_mock,
    ):
        await process_artifact_goal_follow_up_job(
            job_id="artifact_goal_job_123",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_123,
        )

    mark_processing_mock.assert_awaited_once_with("artifact_goal_job_123")
    trigger_mock.assert_awaited_once_with(
        conversation_id="conv_1",
        artifact_id="art_1",
        artifact_type="draft_email",
        label="Email draft",
        action_name="email_sent",
        event_id="evt_1",
        artifact_action_part_id="ctx_action_art_1_email_sent_evt_1",
        summary={"recipient": "sam@example.com"},
        seed_part_id="msg_art_art_1_email_sent_evt_1",
        knowledge_base_scope=None,
    )
    mark_completed_mock.assert_awaited_once_with(make_batch_job_ownership("artifact_goal_job_123"))
    mark_failed_mock.assert_not_awaited()


@pytest.mark.usefixtures("internal_wake_backend")
async def test_process_artifact_goal_follow_up_job_runs_goal_progress_follow_up():
    from agentflow_core.artifacts.follow_up import GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION

    with (
        patch(
            "agentflow_core.batch.internal_wake_jobs.mark_processing",
            new=AsyncMock(side_effect=make_batch_job_ownership),
        ) as mark_processing_mock,
        patch(
            "agentflow_core.batch.internal_wake_jobs.mark_completed", new=AsyncMock(return_value=True)
        ) as mark_completed_mock,
        patch(
            "agentflow_core.batch.internal_wake_jobs.mark_failed", new=AsyncMock(return_value=True)
        ) as mark_failed_mock,
        patch(
            "agentflow_core.agents.artifact_follow_up.trigger_goal_progress_after_artifact_action",
            new=AsyncMock(),
        ) as trigger_mock,
    ):
        await process_artifact_goal_follow_up_job(
            job_id="artifact_goal_job_456",
            request_payload={
                "operation": GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION,
                "conversation_id": "conv_1",
                "artifact_action_part_id": "ctx_action_art_1_email_sent_evt_1",
                "model_policy_overlay": None,
                "budget_context": tenant_budget_context("tenant_a").model_dump(mode="json", by_alias=True),
                "runtime_scope_snapshot": None,
            },
            tenant_id="tenant_a",
            user_id=_USER_123,
        )

    mark_processing_mock.assert_awaited_once_with("artifact_goal_job_456")
    trigger_mock.assert_awaited_once_with(
        conversation_id="conv_1",
        artifact_action_part_id="ctx_action_art_1_email_sent_evt_1",
        knowledge_base_scope=None,
    )
    mark_completed_mock.assert_awaited_once_with(make_batch_job_ownership("artifact_goal_job_456"))
    mark_failed_mock.assert_not_awaited()


@pytest.mark.usefixtures("internal_wake_backend")
async def test_process_artifact_goal_follow_up_job_rejects_invalid_identity_before_claim():
    from agentflow_core.artifacts.follow_up import GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION

    with (
        patch(
            "agentflow_core.batch.internal_wake_jobs.mark_processing",
            new=AsyncMock(side_effect=make_batch_job_ownership),
        ) as mark_processing_mock,
        patch(
            "agentflow_core.batch.internal_wake_jobs.mark_completed", new=AsyncMock(return_value=True)
        ) as mark_completed_mock,
        patch(
            "agentflow_core.batch.internal_wake_jobs.mark_failed", new=AsyncMock(return_value=True)
        ) as mark_failed_mock,
        pytest.raises(ValueError, match="user_id"),
    ):
        await process_artifact_goal_follow_up_job(
            job_id="artifact_goal_job_bad",
            request_payload={
                "operation": GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION,
                "conversation_id": "conv_1",
                "artifact_action_part_id": "ctx_action_art_1_email_sent_evt_1",
                "model_policy_overlay": None,
                "budget_context": tenant_budget_context("tenant_a").model_dump(mode="json", by_alias=True),
                "runtime_scope_snapshot": None,
            },
            tenant_id="tenant_a",
            user_id=None,
        )
    mark_processing_mock.assert_not_awaited()
    mark_completed_mock.assert_not_awaited()
    mark_failed_mock.assert_not_awaited()


async def test_process_async_job_uses_database_registry_for_parent_agent():
    tool_obj = _tool_entry()
    agent = _FakeAgent(name="MainAgent", tools={"search_web": tool_obj}, sub_agents={})
    registry = _FakeRegistry(agent)
    payload = {
        "operation": "tool_async",
        "agent_id": "agent_db_1",
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_1",
        "tool_call_id": "tool_call_1",
        "tool_name": "search_web",
        "parent_call_id": "parent_1",
        "raw_args": '{"query":"test","blocking":false}',
        "tool_auth": "service",
        "tool_supports_async": True,
        "tool_runtime": ToolRuntimeSnapshot(memory_enabled=True, memory_policy=None).to_payload(),
    }

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        installed_agent_registry(registry, tenant="tenant_a"),
        patch("agentflow_core.agents.agent_factory.AgentFactory.create_from_db", new=AsyncMock()) as create_agent_mock,
        patch("agentflow_core.workers.agent_jobs.set_full_context"),
        patch("agentflow_core.workers.agent_jobs.clear_context"),
        patch(
            "agentflow_core.workers.agent_jobs.process_tool_job", new=AsyncMock(return_value=None)
        ) as process_tool_job_mock,
    ):
        await _process_unrestricted_async_job(
            job_id="job_tool_registry",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_123,
        )

    assert registry.agent_ids == ["agent_db_1"]
    create_agent_mock.assert_not_awaited()
    process_tool_job_mock.assert_awaited_once()


@pytest.mark.parametrize("wake", [None, {"wake_reason": "orphaned_wait", "wake_payload": {"source": "sweep"}}])
async def test_process_async_job_dispatches_goal_progress_payload(wake):
    payload = {
        "operation": "goal_progress_follow_up",
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_1",
        "goal_id": "goal_1",
        "goal_version": 4,
        "reason_key": "resumed",
        "eval_environment": "generic",
        **(wake or {}),
    }

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        patch(
            "agentflow_core.workers.agent_jobs.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(agent_id="agent_db_1", scope_partition_key=None, creation_scope=None)
            ),
        ),
        patch("agentflow_core.workers.agent_jobs.set_full_context"),
        patch("agentflow_core.workers.agent_jobs.clear_context"),
        patch(
            "agentflow_core.workers.agent_jobs.process_goal_progress_follow_up_job",
            new=AsyncMock(),
        ) as process_goal_progress_mock,
    ):
        await _process_unrestricted_async_job(
            job_id="job_goal_progress_1",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_123,
        )

    process_goal_progress_mock.assert_awaited_once_with(
        tenant_id="tenant_a",
        job_id="job_goal_progress_1",
        goal_id="goal_1",
        goal_version=4,
        reason_key="resumed",
        user_id=_USER_123,
        eval_environment="generic",
        wake_reason=wake["wake_reason"] if wake else None,
        wake_payload=wake["wake_payload"] if wake else None,
    )


async def test_process_async_job_dispatches_goal_timer_wake():
    wake_payload = {"purpose": "System re-check", "root_call_id": "root_1"}
    payload = {
        "operation": "goal_timer",
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_1",
        "goal_id": "goal_1",
        "continuation_id": "gcont_1",
        "branch_id": "system_recheck",
        "wake_reason": "system_recheck",
        "wake_payload": wake_payload,
    }

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        patch(
            "agentflow_core.workers.agent_jobs.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(agent_id="agent_db_1", scope_partition_key=None, creation_scope=None)
            ),
        ),
        patch("agentflow_core.workers.agent_jobs.set_full_context"),
        patch("agentflow_core.workers.agent_jobs.clear_context"),
        patch(
            "agentflow_core.workers.agent_jobs.process_goal_timer_job",
            new=AsyncMock(),
        ) as process_goal_timer,
    ):
        await _process_unrestricted_async_job(
            job_id="job_system_recheck_1",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_123,
        )

    process_goal_timer.assert_awaited_once_with(
        job_id="job_system_recheck_1",
        goal_id="goal_1",
        continuation_id="gcont_1",
        branch_id="system_recheck",
        wake_reason="system_recheck",
        wake_payload=wake_payload,
    )


async def test_process_async_job_preserves_empty_tool_assignment_snapshot():
    tool_obj = _tool_entry()
    agent = _FakeAgent(name="MainAgent", tools={"search_web": tool_obj}, sub_agents={})
    agent._db_agent_id = "agent_db_1"
    agent._tool_assignment_agent_id = "assignment_agent_1"
    agent._active_tool_policy_fingerprints = {}
    payload = {
        "operation": "tool_async",
        "agent_id": "agent_db_1",
        "executing_agent_id": "executing_child_1",
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_1",
        "tool_call_id": "tool_call_1",
        "tool_name": "search_web",
        "parent_call_id": "parent_1",
        "raw_args": "{}",
        "tool_auth": "service",
        "tool_supports_async": True,
        "tool_runtime": ToolRuntimeSnapshot(memory_enabled=True, memory_policy=None).to_payload(),
    }

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        patch("agentflow_core.agents.agent_factory.AgentFactory.create_from_db", new=AsyncMock(return_value=agent)),
        patch("agentflow_core.workers.agent_jobs.set_full_context"),
        patch("agentflow_core.workers.agent_jobs.clear_context"),
        patch(
            "agentflow_core.workers.agent_jobs.process_tool_job", new=AsyncMock(return_value=None)
        ) as process_tool_job_mock,
    ):
        await _process_unrestricted_async_job(
            job_id="job_tool_assignment_snapshot",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_123,
        )

    kwargs = process_tool_job_mock.await_args.kwargs
    assert kwargs["expected_tool_fingerprints"] == {}
    assert kwargs["tool_assignment_agent_id"] == "assignment_agent_1"
    assert kwargs["executing_agent_id"] == "executing_child_1"


@pytest.mark.parametrize(
    ("registry_factory", "fallback_reason"),
    [
        (_UnavailableRegistry, "registry_unavailable"),
        (_MissingRegistry, "registry_miss"),
    ],
)
async def test_process_async_job_falls_back_to_agent_factory_when_registry_unavailable(
    registry_factory,
    fallback_reason: str,
):
    tool_obj = _tool_entry()
    agent = _FakeAgent(name="MainAgent", tools={"search_web": tool_obj}, sub_agents={})
    registry = registry_factory()
    payload = {
        "operation": "tool_async",
        "agent_id": "agent_db_1",
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_1",
        "tool_call_id": "tool_call_1",
        "tool_name": "search_web",
        "parent_call_id": "parent_1",
        "raw_args": '{"query":"test","blocking":false}',
        "tool_auth": "service",
        "tool_supports_async": True,
        "tool_runtime": ToolRuntimeSnapshot(memory_enabled=True, memory_policy=None).to_payload(),
    }

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        installed_agent_registry(registry, tenant="tenant_a"),
        patch(
            "agentflow_core.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=agent),
        ) as create_agent_mock,
        patch("agentflow_core.workers.agent_jobs.safe_increment") as safe_increment_mock,
        patch("agentflow_core.workers.agent_jobs.set_full_context"),
        patch("agentflow_core.workers.agent_jobs.clear_context"),
        patch(
            "agentflow_core.workers.agent_jobs.process_tool_job", new=AsyncMock(return_value=None)
        ) as process_tool_job_mock,
    ):
        await _process_unrestricted_async_job(
            job_id="job_tool_registry_fallback",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_123,
        )

    assert registry.agent_ids == ["agent_db_1"]
    safe_increment_mock.assert_called_once_with(
        "batch.async_job.agent_registry_fallback",
        tags=["operation:get_agent_by_id", f"reason:{fallback_reason}"],
    )
    create_agent_mock.assert_awaited_once_with("agent_db_1")
    process_tool_job_mock.assert_awaited_once()


async def test_load_async_job_parent_agent_propagates_unexpected_registry_errors():
    registry = _BrokenRegistry()

    with (
        installed_agent_registry(registry, tenant="tenant_a"),
        patch("agentflow_core.agents.agent_factory.AgentFactory.create_from_db", new=AsyncMock()) as create_agent_mock,
        patch("agentflow_core.workers.agent_jobs.safe_increment") as safe_increment_mock,
        pytest.raises(RuntimeError, match="registry exploded"),
    ):
        await _load_async_job_parent_agent("agent_db_1")

    assert registry.agent_ids == ["agent_db_1"]
    create_agent_mock.assert_not_awaited()
    safe_increment_mock.assert_not_called()


async def test_load_async_job_parent_agent_records_fallback_metric_only_after_success():
    registry = _MissingRegistry()

    with (
        installed_agent_registry(registry, tenant="tenant_a"),
        patch("agentflow_core.agents.agent_factory.AgentFactory.create_from_db", new=AsyncMock(return_value=None)),
        patch("agentflow_core.workers.agent_jobs.safe_increment") as safe_increment_mock,
        pytest.raises(AgentRegistryUnavailable, match="could not be loaded"),
    ):
        await _load_async_job_parent_agent("agent_db_1")

    assert registry.agent_ids == ["agent_db_1"]
    safe_increment_mock.assert_not_called()


async def test_load_async_job_parent_agent_wraps_fallback_database_errors():
    registry = _MissingRegistry()

    with (
        installed_agent_registry(registry, tenant="tenant_a"),
        patch(
            "agentflow_core.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(side_effect=SQLAlchemyError("connection lost")),
        ),
        patch("agentflow_core.workers.agent_jobs.safe_increment") as safe_increment_mock,
        pytest.raises(AgentRegistryUnavailable) as exc_info,
    ):
        await _load_async_job_parent_agent("agent_db_1")

    assert registry.agent_ids == ["agent_db_1"]
    assert exc_info.value.operation == "create_from_db"
    assert exc_info.value.agent_id == "agent_db_1"
    safe_increment_mock.assert_not_called()


async def test_load_async_job_parent_agent_preserves_registry_failure_when_fallback_misses():
    registry = _UnavailableRegistry()

    with (
        installed_agent_registry(registry, tenant="tenant_a"),
        patch("agentflow_core.agents.agent_factory.AgentFactory.create_from_db", new=AsyncMock(return_value=None)),
        patch("agentflow_core.workers.agent_jobs.safe_increment") as safe_increment_mock,
        pytest.raises(AgentRegistryUnavailable) as exc_info,
    ):
        await _load_async_job_parent_agent("agent_db_1")

    assert registry.agent_ids == ["agent_db_1"]
    assert exc_info.value.operation == "get_agent_by_id"
    assert exc_info.value.agent_id == "agent_db_1"
    assert isinstance(exc_info.value.__cause__, AgentRegistryUnavailable)
    safe_increment_mock.assert_not_called()


async def test_process_async_job_dispatches_tool_run_from_persisted_payload():
    tool_obj = _tool_entry()
    agent = _FakeAgent(name="MainAgent", tools={"search_web": tool_obj}, sub_agents={})
    payload = {
        "operation": "tool_async",
        "agent_id": "agent_db_1",
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_1",
        "message_id": "msg_1",
        "tool_call_id": "tool_call_1",
        "tool_name": "search_web",
        "parent_call_id": "parent_1",
        "root_call_id": "root_1",
        "raw_args": '{"query":"test","blocking":false}',
        "tool_auth": "service",
        "tool_supports_async": True,
        "persist_trace_phases": True,
        "tool_runtime": ToolRuntimeSnapshot.from_request_context(
            RuntimeContext(
                memory_enabled=True,
                knowledge_bases=[],
                skills=["skill_a"],
                artifacts=[],
            )
        ).to_payload(),
    }

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        patch(
            "agentflow_core.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=agent),
        ),
        patch("agentflow_core.workers.agent_jobs.set_full_context") as set_full_context_mock,
        patch("agentflow_core.workers.agent_jobs.clear_context") as clear_context_mock,
        patch(
            "agentflow_core.workers.agent_jobs.process_tool_job",
            new=AsyncMock(return_value=None),
        ) as process_tool_job_mock,
    ):
        await _process_unrestricted_async_job(
            job_id="job_tool_1",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_123,
        )

    set_full_context_mock.assert_called_once_with(
        bearer_token=None,
        agent_id="agent_db_1",
        auth_principal=ANY,
    )
    auth_principal = set_full_context_mock.call_args.kwargs["auth_principal"]
    assert auth_principal.principal_kind == "human"
    assert auth_principal.token_use == "internal_proxy"
    assert auth_principal.credential_identity is not None
    assert auth_principal.credential_identity.kind == "service"
    assert auth_principal.credential_identity.subject == "background-worker"
    assert auth_principal.user_id == _USER_123
    assert auth_principal.tenant_name == "tenant_a"
    assert get_agent_name() == "MainAgent"
    process_tool_job_mock.assert_awaited_once_with(
        job_id="job_tool_1",
        tool_obj=tool_obj,
        executing_agent_id=None,
        raw_args='{"query":"test","blocking":false}',
        tool_call_id="tool_call_1",
        tool_name="search_web",
        conversation_id="conv_1",
        message_id="msg_1",
        parent_call_id="parent_1",
        root_call_id="root_1",
        persist_trace_phases=True,
        runtime_snapshot=ToolRuntimeSnapshot.from_request_context(
            RuntimeContext(memory_enabled=True, knowledge_bases=[], skills=["skill_a"], artifacts=[])
        ),
        approval_config_override=None,
        has_approval_config_override=False,
        locked_arguments={},
        filled_arguments=None,
        timeout_seconds=BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS,
    )
    clear_context_mock.assert_called_once()


async def test_process_async_job_normalizes_empty_tool_raw_args_to_empty_object():
    tool_obj = _tool_entry()
    agent = _FakeAgent(name="MainAgent", tools={"empty_args_tool": tool_obj}, sub_agents={})
    payload = {
        "operation": "tool_async",
        "agent_id": "agent_db_1",
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_1",
        "message_id": "msg_1",
        "tool_call_id": "tool_call_1",
        "tool_name": "empty_args_tool",
        "parent_call_id": "parent_1",
        "root_call_id": "root_1",
        "raw_args": "",
        "tool_auth": "service",
        "tool_supports_async": True,
        "tool_runtime": ToolRuntimeSnapshot(memory_enabled=True, memory_policy=None).to_payload(),
    }

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        patch("agentflow_core.agents.agent_factory.AgentFactory.create_from_db", new=AsyncMock(return_value=agent)),
        patch("agentflow_core.workers.agent_jobs.set_full_context"),
        patch("agentflow_core.workers.agent_jobs.clear_context"),
        patch(
            "agentflow_core.workers.agent_jobs.process_tool_job", new=AsyncMock(return_value=None)
        ) as process_tool_job_mock,
    ):
        await _process_unrestricted_async_job(
            job_id="job_empty_tool_args",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_123,
        )

    process_tool_job_mock.assert_awaited_once()
    assert process_tool_job_mock.await_args.kwargs["raw_args"] == "{}"


async def test_process_async_job_preserves_tool_approval_override_from_parent_agent():
    tool_obj = _tool_entry()
    approval_override = SimpleNamespace(enabled=False)
    agent = _FakeAgent(
        name="MainAgent",
        tools={"search_web": tool_obj},
        sub_agents={},
        approval_overrides={"search_web": approval_override},
    )
    payload = {
        "operation": "tool_async",
        "agent_id": "agent_db_1",
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_1",
        "tool_call_id": "tool_call_1",
        "tool_name": "search_web",
        "parent_call_id": "parent_1",
        "root_call_id": "root_1",
        "raw_args": '{"query":"test","blocking":false}',
        "tool_auth": "service",
        "tool_supports_async": True,
        "tool_runtime": ToolRuntimeSnapshot(memory_enabled=True, memory_policy=None).to_payload(),
    }

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        patch(
            "agentflow_core.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=agent),
        ),
        patch("agentflow_core.workers.agent_jobs.set_full_context"),
        patch("agentflow_core.workers.agent_jobs.clear_context"),
        patch(
            "agentflow_core.workers.agent_jobs.process_tool_job",
            new=AsyncMock(return_value=None),
        ) as process_tool_job_mock,
    ):
        await _process_unrestricted_async_job(
            job_id="job_tool_approval",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_123,
        )

    process_tool_job_mock.assert_awaited_once()
    kwargs = process_tool_job_mock.await_args.kwargs
    assert kwargs["approval_config_override"] is approval_override
    assert kwargs["has_approval_config_override"] is True
    assert kwargs["timeout_seconds"] == BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS


async def test_process_async_job_rejects_tool_async_support_drift():
    tool_obj = SimpleNamespace(role=ExecutionType.TOOL, auth="service", supports_async=False)
    agent = _FakeAgent(name="MainAgent", tools={"search_web": tool_obj}, sub_agents={})
    payload = {
        "operation": "tool_async",
        "agent_id": "agent_db_1",
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_1",
        "tool_call_id": "tool_call_1",
        "tool_name": "search_web",
        "parent_call_id": "parent_1",
        "root_call_id": "root_1",
        "raw_args": '{"query":"test","blocking":false}',
        "tool_auth": "service",
        "tool_supports_async": True,
        "tool_runtime": ToolRuntimeSnapshot(memory_enabled=True, memory_policy=None).to_payload(),
    }

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        patch("agentflow_core.agents.agent_factory.AgentFactory.create_from_db", new=AsyncMock(return_value=agent)),
        patch("agentflow_core.workers.agent_jobs.set_full_context"),
        patch("agentflow_core.workers.agent_jobs.clear_context"),
        patch("agentflow_core.workers.agent_jobs.process_tool_job", new=AsyncMock()) as process_tool_job_mock,
        pytest.raises(ValueError, match="no longer supports async execution"),
    ):
        await _process_unrestricted_async_job(
            job_id="job_tool_drift",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_123,
        )

    process_tool_job_mock.assert_not_awaited()


@pytest.mark.parametrize("workspace_member", [False, True])
async def test_process_async_job_rejects_tool_auth_drift_or_unlinked_workspace_account(workspace_member):
    from uuid import uuid4

    from agentflow_core.teams.identity import teams_member_identity

    actor = teams_member_identity(uuid4(), uuid4()).user_id if workspace_member else _USER_123
    tool_obj = SimpleNamespace(role=ExecutionType.TOOL, auth="internal", supports_async=True)
    agent = _FakeAgent(name="MainAgent", tools={"search_web": tool_obj}, sub_agents={})
    payload = {
        "operation": "tool_async",
        "agent_id": "agent_db_1",
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_1",
        "tool_call_id": "tool_call_1",
        "tool_name": "search_web",
        "parent_call_id": "parent_1",
        "root_call_id": "root_1",
        "raw_args": '{"query":"test","blocking":false}',
        "tool_auth": "internal" if workspace_member else "service",
        "tool_supports_async": True,
        "tool_runtime": ToolRuntimeSnapshot(memory_enabled=True, memory_policy=None).to_payload(),
    }

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        patch("agentflow_core.agents.agent_factory.AgentFactory.create_from_db", new=AsyncMock(return_value=agent)),
        patch("agentflow_core.workers.agent_jobs.process_tool_job", new=AsyncMock()) as process_tool_job_mock,
        pytest.raises(ValueError, match="connected personal account" if workspace_member else "auth policy drifted"),
    ):
        await _process_unrestricted_async_job(
            job_id="job_tool_auth_drift",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=actor,
        )

    process_tool_job_mock.assert_not_awaited()


@pytest.mark.parametrize(
    ("role", "should_persist"),
    [
        ("tool", True),
        ("sub-agent", False),
    ],
)
async def test_background_runner_only_projects_interactions_for_plain_tool_jobs(role, should_persist, monkeypatch):
    reserve_seq = AsyncMock(return_value=17)
    record_interaction = AsyncMock()
    monkeypatch.setattr("agentflow_core.conversation_part_store.reserve_conversation_part_seq_block", reserve_seq)
    monkeypatch.setattr(
        "agentflow_core.workers.background_execution.ExecutionService.record_interaction_event", record_interaction
    )

    interaction = Event(
        EventType.APPROVAL_REQUIRED,
        call_id="nested_tool_call",
        parent_call_id="sub_agent_call",
        root_call_id="root_call",
        content={"id": "approval_1"},
    )
    terminal = Event.end(call_id="root_call", result={"ok": True})

    result, status, _run_metadata = await _consume_background_runner_events(
        runner=_event_stream(interaction, terminal),
        conversation_id="conv_1",
        root_call_id="root_call",
        job_id="job_1",
        role=role,
        tool_call_id="sub_agent_call",
    )

    assert result == {"ok": True}
    assert status == "completed"
    assert record_interaction.await_count == int(should_persist)


async def test_background_runner_treats_error_message_end_payload_as_success():
    payload = {"data": [1], "error_message": "2 of 10 fetches failed", "error_type": "PartialFetchWarning"}

    result, status, _run_metadata = await _consume_background_runner_events(
        runner=_event_stream(Event.end(call_id="root_call", result=payload)),
        conversation_id=None,
        root_call_id="root_call",
        job_id="job_1",
        role="tool",
        tool_call_id="tool_call",
    )

    assert result == payload
    assert status == "completed"


async def test_background_runner_treats_error_event_as_failure():
    result, status, _run_metadata = await _consume_background_runner_events(
        runner=_event_stream(Event.error(call_id="root_call", error_message="boom", error_type="RuntimeError")),
        conversation_id=None,
        root_call_id="root_call",
        job_id="job_1",
        role="tool",
        tool_call_id="tool_call",
    )

    assert result == {"error_message": "boom", "error_type": "RuntimeError"}
    assert status == "failed"


async def test_background_runner_treats_success_false_end_payload_as_failure():
    payload = {"success": False, "error_message": "boom", "error_type": "ToolError"}

    result, status, _run_metadata = await _consume_background_runner_events(
        runner=_event_stream(Event.end(call_id="root_call", result=payload)),
        conversation_id=None,
        root_call_id="root_call",
        job_id="job_1",
        role="tool",
        tool_call_id="tool_call",
    )

    assert result == payload
    assert status == "failed"


@pytest.mark.parametrize(
    ("continuation", "policy", "current_approval", "expected_approval"),
    [
        (
            False,
            None,
            ApprovalConfig(timeout_seconds=120),
            ApprovalConfig(timeout_seconds=60, escalate_on_timeout=True),
        ),
        (True, None, ApprovalConfig(timeout_seconds=120), ApprovalConfig(timeout_seconds=120)),
        (True, "always", None, ApprovalConfig()),
        (True, "never", ApprovalConfig(timeout_seconds=120), None),
    ],
)
async def test_process_async_job_dispatches_sub_agent_run_from_persisted_payload(
    continuation, policy, current_approval, expected_approval
):
    sub_agent = _sub_agent_entry()
    agent = _FakeAgent(name="MainAgent", tools={}, sub_agents={"MeetingsAgent": sub_agent})
    scoped_history = [{"role": "user", "content": "previous"}]
    payload = {
        "operation": "sub_agent_async",
        "agent_id": "agent_db_1",
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_2",
        "message_id": "msg_2",
        "tool_call_id": "sub_call_1",
        "tool_name": "MeetingsAgent",
        "parent_call_id": "parent_2",
        "root_call_id": "root_2",
        "raw_args": '{"message":"find meetings","blocking":false}',
        "scoped_history": scoped_history,
        "selected_tools": ["search_web"] if continuation else [],
        "continuation_message": "Refine the meeting summary" if continuation else None,
        "depth": 2,
        "initial_seq": 77,
        "seq_block_end": 65613,
        "include_reasoning": False,
        "max_tokens": 321,
        "top_p": 0.55,
        "frequency_penalty": -0.25,
        "presence_penalty": 0.75,
        "model": "openai/gpt-5.4",
        "requested_arguments": {"model": "openai/gpt-5.4", "reasoning_effort": "high"},
        "reasoning": {"mode": "effort", "effort": "high"},
        "show_reasoning": False,
        "verbosity": "low",
        "persist_trace_phases": True,
        "request_context": RuntimeContext(
            memory_enabled=True,
            user_timezone="UTC",
            agent_invocation_mode=AgentInvocationMode.DELEGATED,
        ).to_payload(),
        "approval_config": {
            "enabled": True,
            "timeout_seconds": 60,
            "escalate_on_timeout": True,
        },
    }
    if continuation:
        payload["continued_from_task_id"] = "sub_agent_previous"
        payload["continuation_approval_policy"] = policy

    with (
        patch.object(
            agent.tool_manager,
            "get_effective_approval_config",
            return_value=current_approval,
            create=True,
        ),
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        patch(
            "agentflow_core.agents.agent_factory.AgentFactory.create_from_db",
            new=AsyncMock(return_value=agent),
        ),
        patch("agentflow_core.workers.agent_jobs.set_full_context") as set_full_context_mock,
        patch("agentflow_core.workers.agent_jobs.clear_context") as clear_context_mock,
        patch(
            "agentflow_core.workers.agent_jobs.process_sub_agent_job",
            new=AsyncMock(return_value=None),
        ) as process_sub_agent_job_mock,
    ):
        await _process_unrestricted_async_job(
            job_id="job_sub_1",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_456,
        )

    set_full_context_mock.assert_called_once_with(
        bearer_token=None,
        agent_id="agent_db_1",
        auth_principal=ANY,
    )
    auth_principal = set_full_context_mock.call_args.kwargs["auth_principal"]
    assert auth_principal.principal_kind == "human"
    assert auth_principal.token_use == "internal_proxy"
    assert auth_principal.credential_identity is not None
    assert auth_principal.credential_identity.kind == "service"
    assert auth_principal.user_id == _USER_456
    assert auth_principal.tenant_name == "tenant_a"
    process_sub_agent_job_mock.assert_awaited_once_with(
        job_id="job_sub_1",
        sub_agent=sub_agent,
        raw_args='{"message":"find meetings","blocking":false}',
        tool_call_id="sub_call_1",
        tool_name="MeetingsAgent",
        conversation_id="conv_2",
        message_id="msg_2",
        parent_call_id="parent_2",
        root_call_id="root_2",
        scoped_history=scoped_history,
        selected_tools=["search_web"] if continuation else [],
        continuation_message="Refine the meeting summary" if continuation else None,
        depth=2,
        initial_seq=77,
        seq_block_end=65613,
        include_reasoning=False,
        temperature=None,
        max_tokens=321,
        top_p=0.55,
        frequency_penalty=-0.25,
        presence_penalty=0.75,
        show_reasoning=False,
        voice=None,
        style=None,
        verbosity="low",
        skip_initial_pending_injection_check=False,
        # This payload predates send-time threading, so the child falls back to
        # its own run start rather than the dispatcher's delegated-query instant.
        user_turn_started_at=None,
        persist_trace_phases=True,
        request_context=RuntimeContext(
            memory_enabled=True,
            user_timezone="UTC",
            agent_invocation_mode=AgentInvocationMode.DELEGATED,
        ),
        approval_config=expected_approval,
        approval_wait_id=None,
        timeout_seconds=BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS,
    )
    clear_context_mock.assert_called_once()


async def test_process_async_job_rejects_empty_sub_agent_raw_args():
    sub_agent = _sub_agent_entry()
    agent = _FakeAgent(name="MainAgent", tools={}, sub_agents={"MeetingsAgent": sub_agent})
    payload = {
        "operation": "sub_agent_async",
        "agent_id": "agent_db_1",
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_2",
        "message_id": "msg_2",
        "tool_call_id": "sub_call_1",
        "tool_name": "MeetingsAgent",
        "parent_call_id": "parent_2",
        "root_call_id": "root_2",
        "raw_args": "",
    }

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        patch("agentflow_core.agents.agent_factory.AgentFactory.create_from_db", new=AsyncMock(return_value=agent)),
        patch("agentflow_core.workers.agent_jobs.set_full_context"),
        patch("agentflow_core.workers.agent_jobs.clear_context"),
        patch("agentflow_core.workers.agent_jobs.process_sub_agent_job", new=AsyncMock()) as process_sub_agent_job_mock,
        pytest.raises(ValueError, match="raw_args is required"),
    ):
        await _process_unrestricted_async_job(
            job_id="job_empty_sub_args",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_456,
        )

    process_sub_agent_job_mock.assert_not_awaited()


@pytest.mark.parametrize(
    ("invalid_controls", "error"),
    [
        ({"skip_initial_pending_injection_check": "true"}, "skip_initial_pending_injection_check must be a boolean"),
        ({"selected_tools": "search_web"}, "'selected_tools' must be a list"),
        ({"selected_tools": {"search_web": True}}, "'selected_tools' must be a list"),
        ({"selected_tools": ["search_web", "search_web"]}, "'selected_tools' contains duplicate value 'search_web'"),
    ],
    ids=["bad-pending-flag", "string-selection", "object-selection", "duplicate-selection"],
)
async def test_process_async_job_rejects_invalid_sub_agent_controls(invalid_controls, error):
    sub_agent = _sub_agent_entry()
    agent = _FakeAgent(name="MainAgent", tools={}, sub_agents={"MeetingsAgent": sub_agent})
    payload = {
        "operation": "sub_agent_async",
        "agent_id": "agent_db_1",
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_2",
        "message_id": "msg_2",
        "tool_call_id": "sub_call_1",
        "tool_name": "MeetingsAgent",
        "parent_call_id": "parent_2",
        "root_call_id": "root_2",
        "raw_args": '{"message":"find meetings","blocking":false}',
        "depth": 1,
        **invalid_controls,
    }

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        patch("agentflow_core.agents.agent_factory.AgentFactory.create_from_db", new=AsyncMock(return_value=agent)),
        patch("agentflow_core.workers.agent_jobs.set_full_context"),
        patch("agentflow_core.workers.agent_jobs.clear_context"),
        patch("agentflow_core.workers.agent_jobs.process_sub_agent_job", new=AsyncMock()) as process_sub_agent_job_mock,
        pytest.raises(ValueError, match=error),
    ):
        await _process_unrestricted_async_job(
            job_id="job_bad_sub_agent_bool",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_456,
        )

    process_sub_agent_job_mock.assert_not_awaited()


async def test_process_async_job_rejects_non_bool_persist_trace_phases_flag():
    sub_agent = _sub_agent_entry()
    agent = _FakeAgent(name="MainAgent", tools={}, sub_agents={"MeetingsAgent": sub_agent})
    payload = {
        "operation": "sub_agent_async",
        "agent_id": "agent_db_1",
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_2",
        "message_id": "msg_2",
        "tool_call_id": "sub_call_1",
        "tool_name": "MeetingsAgent",
        "parent_call_id": "parent_2",
        "root_call_id": "root_2",
        "raw_args": '{"message":"find meetings","blocking":false}',
        "depth": 1,
        "persist_trace_phases": "true",
    }

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        patch("agentflow_core.agents.agent_factory.AgentFactory.create_from_db", new=AsyncMock(return_value=agent)),
        patch("agentflow_core.workers.agent_jobs.set_full_context"),
        patch("agentflow_core.workers.agent_jobs.clear_context"),
        patch("agentflow_core.workers.agent_jobs.process_sub_agent_job", new=AsyncMock()) as process_sub_agent_job_mock,
        pytest.raises(ValueError, match="persist_trace_phases must be a boolean"),
    ):
        await _process_unrestricted_async_job(
            job_id="job_bad_persist_trace_bool",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_456,
        )

    process_sub_agent_job_mock.assert_not_awaited()


async def test_process_async_job_rejects_sub_agent_without_delegated_depth():
    """A background sub-agent is always delegated; a payload missing depth (or at
    the root depth 0) fails loudly rather than running at the conversation root."""
    sub_agent = _sub_agent_entry()
    agent = _FakeAgent(name="MainAgent", tools={}, sub_agents={"MeetingsAgent": sub_agent})
    payload = {
        "operation": "sub_agent_async",
        "agent_id": "agent_db_1",
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_2",
        "message_id": "msg_2",
        "tool_call_id": "sub_call_1",
        "tool_name": "MeetingsAgent",
        "parent_call_id": "parent_2",
        "root_call_id": "root_2",
        "raw_args": '{"message":"find meetings","blocking":false}',
        "depth": 0,
    }

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        patch("agentflow_core.agents.agent_factory.AgentFactory.create_from_db", new=AsyncMock(return_value=agent)),
        patch("agentflow_core.workers.agent_jobs.set_full_context"),
        patch("agentflow_core.workers.agent_jobs.clear_context"),
        patch("agentflow_core.workers.agent_jobs.process_sub_agent_job", new=AsyncMock()) as process_sub_agent_job_mock,
        pytest.raises(ValueError, match="depth"),
    ):
        await _process_unrestricted_async_job(
            job_id="job_bad_sub_agent_depth",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_456,
        )

    process_sub_agent_job_mock.assert_not_awaited()


@pytest.mark.parametrize(
    ("field_name", "field_value", "error"),
    [
        ("agent_id", " agent_db_1", "agent_id cannot include leading or trailing whitespace"),
        ("conversation_id", " conv_2", "conversation_id cannot include leading or trailing whitespace"),
        ("agent_id", 42, "agent_id"),
        ("conversation_id", 42, "conversation_id"),
        ("agent_id", "", "agent_id"),
    ],
)
async def test_async_dispatch_rejects_invalid_explicit_ids_before_lookup(field_name, field_value, error):
    payload = {
        "operation": "sub_agent_async",
        "background_auth_mode": "internal_proxy",
        "agent_id": "agent_db_1",
        "conversation_id": "conv_2",
        "tool_call_id": "sub_call_1",
        "tool_name": "MeetingsAgent",
        "parent_call_id": "parent_2",
        "root_call_id": "root_2",
        "raw_args": '{"message":"find meetings","blocking":false}',
        field_name: field_value,
    }
    registry = SimpleNamespace(get_agent_by_id=AsyncMock())
    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        installed_agent_registry(registry, tenant="tenant_a"),
        patch(
            "agentflow_core.workers.agent_jobs.ConversationService.get_conversation", new=AsyncMock()
        ) as conversation,
        patch("agentflow_core.agents.agent_factory.AgentFactory.create_from_db", new=AsyncMock()) as create_agent,
        patch("agentflow_core.workers.agent_jobs.process_sub_agent_job", new=AsyncMock()) as process_sub_agent_job_mock,
        pytest.raises(ValueError, match=error),
    ):
        await _process_unrestricted_async_job(
            job_id="job_bad_id",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_456,
        )

    create_agent.assert_not_awaited()
    registry.get_agent_by_id.assert_not_awaited()
    conversation.assert_not_awaited()
    process_sub_agent_job_mock.assert_not_awaited()


async def test_process_async_job_skips_cancelled_job_before_agent_resolution():
    payload = {
        "operation": "tool_async",
        "agent_id": "agent_db_1",
        "tool_call_id": "tool_call_1",
        "tool_name": "search_web",
        "parent_call_id": "parent_1",
        "raw_args": "{}",
    }

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "cancelled"})),
        patch("agentflow_core.agents.agent_factory.AgentFactory.create_from_db", new=AsyncMock()) as create_agent,
        patch("agentflow_core.workers.agent_jobs.set_full_context") as set_full_context_mock,
        patch("agentflow_core.workers.agent_jobs.process_tool_job", new=AsyncMock()) as process_tool_job_mock,
    ):
        await _process_unrestricted_async_job(
            job_id="job_cancelled",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_456,
        )

    create_agent.assert_not_awaited()
    set_full_context_mock.assert_not_called()
    process_tool_job_mock.assert_not_awaited()


async def test_process_async_job_rejects_missing_background_auth_mode():
    payload = {
        "operation": "tool_async",
        "agent_id": "agent_db_1",
        "tool_call_id": "tool_call_1",
        "tool_name": "search_web",
        "parent_call_id": "parent_1",
        "raw_args": "{}",
    }

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        pytest.raises(ValueError, match="background_auth_mode='internal_proxy'"),
    ):
        await _process_unrestricted_async_job(
            job_id="job_missing_auth_mode",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_456,
        )


@pytest.mark.parametrize(
    ("marker", "message"),
    [
        (None, "background_auth_mode='internal_proxy'"),
        ("internal_proxy", "Internal proxy authentication is unavailable"),
    ],
)
async def test_queued_job_requires_current_proxy_before_conversation_lookup(monkeypatch, marker, message):
    configure_test_internal_proxy(monkeypatch, available=False)
    payload = {
        "operation": "tool_async",
        "conversation_id": "conv_requires_lookup",
        "tool_call_id": "tool_call_1",
        "tool_name": "search_web",
        "parent_call_id": "parent_1",
        "raw_args": "{}",
    }

    if marker is not None:
        payload["background_auth_mode"] = marker

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        patch(
            "agentflow_core.workers.agent_jobs.ConversationService.get_conversation", new=AsyncMock()
        ) as get_conversation,
        pytest.raises(ValueError, match=message),
    ):
        await _process_unrestricted_async_job(
            job_id="job_missing_auth_mode",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_456,
        )

    get_conversation.assert_not_awaited()


async def test_process_async_job_runs_queued_tool_in_the_queuing_conversation_partition():
    from agentflow_core.conversation_scope import ConversationCreationScope, ConversationScopeSegment
    from agentflow_core.execution.runtime_partition import (
        current_personal_scope_partition,
        current_runtime_creation_scope,
        current_runtime_scope_partition,
    )
    from agentflow_core.identity.scope_partition import canonical_scope_partition

    scope = ConversationCreationScope(
        path=[
            ConversationScopeSegment(
                provider="scope-provider", scope_type="account", scope_id="account-123", display_name="Original account"
            )
        ]
    )
    scope_path = [{"provider": "scope-provider", "scopeType": "account", "scopeId": "account-123"}]
    partition = canonical_scope_partition("tenant_a", scope_path)
    runtime_scope = {
        "runtime_provider": "scope-provider",
        "runtime_scope_path": scope_path,
        "runtime_effective_config": {"settings": {"model": {"selectedChatAgentId": "agent-scoped"}}},
        "runtime_context": {"provider": "scope-provider", "scopePath": scope_path},
    }
    tool_obj = _tool_entry()
    agent = _FakeAgent(name="MainAgent", tools={"search_web": tool_obj}, sub_agents={})
    payload = {
        "operation": "tool_async",
        "agent_id": "agent_db_1",
        "background_auth_mode": "internal_proxy",
        "conversation_id": "conv_scoped",
        "tool_call_id": "tool_call_1",
        "tool_name": "search_web",
        "parent_call_id": "parent_1",
        "raw_args": "{}",
        "tool_auth": "service",
        "tool_supports_async": True,
        "tool_runtime": ToolRuntimeSnapshot.from_request_context(RuntimeContext(memory_enabled=True)).to_payload(),
        "runtime_scope_snapshot": runtime_scope,
    }
    observed: list[tuple[str | None, str | None, str | None, tuple[dict[str, object], ...], dict[str, object]]] = []

    async def _observe_partition(**_kwargs) -> None:
        assert current_runtime_creation_scope("tenant_a", partition) == scope
        principal = get_auth_principal()
        assert principal is not None
        observed.append(
            (
                current_runtime_scope_partition(),
                current_personal_scope_partition(),
                principal.runtime_provider,
                principal.runtime_scope_path,
                principal.runtime_effective_config,
            )
        )

    with (
        patch("agentflow_core.workers.agent_jobs.get_status", new=AsyncMock(return_value={"status": "queued"})),
        patch(
            "agentflow_core.workers.agent_jobs.ConversationService.get_conversation",
            new=AsyncMock(
                return_value=SimpleNamespace(agent_id="agent_db_1", scope_partition_key=partition, creation_scope=scope)
            ),
        ) as get_conversation,
        patch("agentflow_core.agents.agent_factory.AgentFactory.create_from_db", new=AsyncMock(return_value=agent)),
        patch("agentflow_core.workers.agent_jobs.process_tool_job", new=AsyncMock(side_effect=_observe_partition)),
    ):
        await _process_unrestricted_async_job(
            job_id="job_scoped_tool",
            request_payload=payload,
            tenant_id="tenant_a",
            user_id=_USER_123,
        )

    get_conversation.assert_awaited_once_with("conv_scoped")
    assert observed == [
        (
            partition,
            partition,
            "scope-provider",
            ({"provider": "scope-provider", "scopeType": "account", "scopeId": "account-123"},),
            {"settings": {"model": {"selectedChatAgentId": "agent-scoped"}}},
        )
    ]
    assert current_runtime_scope_partition() is None


@pytest.mark.parametrize("shape", ["object", "text", "array"])
async def test_background_completion_retains_full_client_bounded_result(shape):
    from agentflow_core.artifacts.result_preview import bounded_tool_result_to_jsonable
    from agentflow_core.job_control.background_result import background_result_output_data

    document = "x" * 600_000 + "END_OF_DOCUMENT"
    if shape == "object":
        payload = {"document": document}
        expected_output = payload
    elif shape == "text":
        payload = document
        expected_output = {"result": document, "type": "string"}
    else:
        payload = [{"document": document}]
        expected_output = {"result": payload, "type": "other"}

    async def runner():
        yield Event.end(call_id="background_large", result=bounded_tool_result_to_jsonable(payload))

    result, status, _run_metadata = await _consume_background_runner_events(
        runner=runner(),
        conversation_id=None,
        root_call_id=None,
        job_id="job_large",
        role="tool",
        tool_call_id="background_large",
    )
    assert status == "completed"
    assert result == payload
    assert background_result_output_data(result) == expected_output
