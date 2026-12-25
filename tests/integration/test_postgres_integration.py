"""
Integration tests for PostgreSQL database backend.

These tests validate the complete PostgreSQL integration including:
- Agent persistence and retrieval
- Conversation and message storage
- Tool call tracking
- Execution metrics
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
import os
import uuid

import pytest

from agentflow_core.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.conversation_call_store import ConversationCallStore
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.agent_models import AgentConfig
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture


@pytest.fixture
async def writer_principal(requires_database: str) -> AsyncIterator[AuthenticatedPrincipal]:  # noqa: ARG001 - database gate
    tenant = os.environ["TENANT"]
    clear_context()
    principal = set_full_context_fixture(
        bearer_token=None,
        tenant_id=tenant,
        user_id=canonical_test_user_id(f"postgres-writer-{uuid.uuid4().hex}"),
    )
    try:
        # clear_context() unbinds the routing tenant requires_database set; rebind it as the auth dependency would.
        async with tenant_context(tenant):
            yield principal
    finally:
        clear_context()


@asynccontextmanager
async def _live_writer(
    conversation_id: str,
    call_id: str,
    user_id: str,
    *,
    message_id: str | None = None,
    agent_id: str | None = None,
) -> AsyncIterator[None]:
    async with standalone_conversation_writer(
        conversation_id=conversation_id,
        call_id=call_id,
        parent_call_id=None,
        user_id=user_id,
        message_id=message_id,
        agent_id=agent_id,
    ) as run:
        assert run is not None
        with bind_response_root(call_id):
            yield
            assert await settle_conversation_run(run_id=run.id, status="completed") is None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _build_test_agent_config(name_prefix: str = "TestIntegrationAgent") -> AgentConfig:
    suffix = uuid.uuid4().hex[:8]
    return AgentConfig(
        id=f"test-agent-{suffix}",
        name=f"{name_prefix}-{suffix}",
        description="Agent for integration testing",
        icon="test",
        sub_agent_count=0,
        llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.7},
        created_at=_utc_now(),
        updated_at=_utc_now(),
        is_active=True,
    )


@pytest.mark.integration
@pytest.mark.usefixtures("requires_database")
class TestPostgreSQLIntegration:
    """Integration tests for PostgreSQL database functionality."""

    async def test_agent_persistence_crud(self):
        """Test complete agent CRUD operations using direct database calls."""
        db = await get_database()

        # Create test agent
        test_agent = _build_test_agent_config()

        # Test create
        saved_agent = await AgentCatalogStore(db).create_agent(test_agent)
        assert saved_agent is not None
        assert saved_agent.id == test_agent.id

        # Test retrieve by ID
        retrieved = await AgentDefinitionStore(db).get_agent(test_agent.id)
        assert retrieved is not None
        assert retrieved.name == test_agent.name
        assert retrieved.id == test_agent.id

        # Test retrieve by name
        retrieved_by_name = await AgentDefinitionStore(db).get_agent_by_name(test_agent.name)
        assert retrieved_by_name is not None
        assert retrieved_by_name.id == test_agent.id

        # Test update
        updates = {"description": "Updated description"}
        updated_agent = await AgentCatalogStore(db).update_agent(test_agent.id, updates)
        assert updated_agent is not None
        assert updated_agent.description == "Updated description"

        # Cleanup
        await AgentCatalogStore(db).delete_agent(test_agent.id)

    async def test_conversation_flow(self, writer_principal: AuthenticatedPrincipal):
        """Test complete conversation creation and message flow."""
        db = await get_database()
        test_agent = await AgentCatalogStore(db).create_agent(_build_test_agent_config("ConversationFlowAgent"))
        conversation_id = None
        try:
            # Create conversation
            conversation = await ConversationService.create_conversation(
                title="Test Conversation",
                agent_id=test_agent.id,
                owner_user_id=writer_principal.user_id,
            )

            assert conversation is not None
            assert conversation.id.startswith("conv_")
            assert conversation.title == "Test Conversation"
            conversation_id = conversation.id

            # Add user message part
            user_part = await ConversationService.add_user_message_part(
                conversation_id=conversation_id, content="Hello, this is a test message", seq=0
            )

            assert user_part is not None
            assert user_part.part_type == "user"
            assert user_part.content == "Hello, this is a test message"

            # Add agent text segment
            call_id = f"call-{uuid.uuid4().hex[:8]}"
            async with _live_writer(
                conversation_id,
                call_id,
                writer_principal.user_id,
                message_id=user_part.id,
                agent_id=test_agent.id,
            ):
                agent_part = await ExecutionService.record_agent_text_segment(
                    conversation_id=conversation_id,
                    call_id=call_id,
                    parent_call_id=None,
                    root_call_id=call_id,
                    content="Hello! I'm here to help with your test.",
                    seq=1,
                )

            assert agent_part is not None
            assert agent_part.part_type == "agent_text"

            # Get conversation parts
            parts = await ConversationService.get_conversation_parts(conversation_id)

            assert len(parts) == 2
            assert parts[0].part_type == "user"
            assert parts[1].part_type == "agent_text"

            # Update conversation title
            updated_conv = await ConversationService.update_conversation(
                conversation_id, title="Updated Test Conversation"
            )

            assert updated_conv is not None
            assert updated_conv.title == "Updated Test Conversation"

            # Cleanup
            deleted = await ConversationService.delete_conversation(conversation_id)
            conversation_id = None
            assert deleted is True
        finally:
            if conversation_id is not None:
                await ConversationService.delete_conversation(conversation_id)
            await AgentCatalogStore(db).delete_agent(test_agent.id)

    async def test_tool_execution_tracking(self, writer_principal: AuthenticatedPrincipal):
        """Test tool execution tracking and metrics."""
        call_id = f"call-{uuid.uuid4().hex[:8]}"

        # Create conversation first
        conversation = await ConversationService.create_conversation(
            title="Tool Test", owner_user_id=writer_principal.user_id
        )
        conversation_id = conversation.id

        async with _live_writer(conversation_id, call_id, writer_principal.user_id):
            # Start execution part
            part = await ExecutionService.start_execution_part(
                call_id=call_id,
                conversation_id=conversation_id,
                tool_name="test_tool",
                part_type="tool_request",
                input_data={"param": "value"},
                parent_call_id=None,
                root_call_id=call_id,
                seq=0,
            )

            assert part is not None
            assert part.call_id == call_id
            assert part.status == "running"

            # Complete execution part
            completed = await ExecutionService.complete_execution_part(
                part_id=part.id,
                output_data={"result": "success"},
                status="completed",
                seq=1,
            )

            assert completed is not None
            assert completed.status == "completed"
            assert completed.output_data == {"result": "success"}
            assert completed.duration_ms is not None

            # Retrieve via parts
            db = await get_database()
            parts = await ConversationCallStore(db).get_parts_by_call_id(call_id)
            assert len(parts) == 2
            request_part = next(p for p in parts if p.part_type == "tool_request")
            response_part = next(p for p in parts if p.part_type == "tool_response")
            assert request_part.tool_name == "test_tool"
            assert request_part.seq == 0
            assert response_part.seq == 1

        # Cleanup
        await ConversationService.delete_conversation(conversation_id)

    async def test_execution_metrics(self, writer_principal: AuthenticatedPrincipal):
        """Test execution metrics logging and retrieval."""
        call_id = f"call-{uuid.uuid4().hex[:8]}"

        # Create conversation and execution
        conversation = await ConversationService.create_conversation(owner_user_id=writer_principal.user_id)
        conversation_id = conversation.id
        async with _live_writer(conversation_id, call_id, writer_principal.user_id):
            await ExecutionService.start_execution_part(
                call_id=call_id,
                conversation_id=conversation_id,
                tool_name="test_tool",
                part_type="tool_request",
                input_data={},
                parent_call_id=None,
                root_call_id=call_id,
                seq=0,
            )

            # Create execution metrics
            from agentflow_core.models.executable import ExecutionMetrics

            metrics = ExecutionMetrics(
                total_tokens=100,
                input_tokens=50,
                output_tokens=50,
                total_cost=0.01,
                llm_calls=1,
                models_used=["gpt-4o-mini"],
            )

            metric_data = await ExecutionService.log_execution_metrics(
                call_id=call_id,
                conversation_id=conversation_id,
                execution_type=ExecutionType.TOOL,
                metrics=metrics,
            )

            assert metric_data is not None
            assert metric_data.total_tokens == 100
            assert metric_data.total_cost == Decimal("0.01")

            # Get metrics for call
            call_metrics = await ExecutionService.get_execution_metrics(call_id)
            assert len(call_metrics) == 1
            assert call_metrics[0].total_tokens == 100

        # Cleanup
        await ConversationService.delete_conversation(conversation_id)

    async def test_execution_metrics_survive_conversation_delete(self, writer_principal: AuthenticatedPrincipal):
        """Deleting a conversation preserves its cost / token-spend audit rows."""
        call_id = f"call-{uuid.uuid4().hex[:8]}"

        conversation = await ConversationService.create_conversation(owner_user_id=writer_principal.user_id)
        conversation_id = conversation.id
        async with _live_writer(conversation_id, call_id, writer_principal.user_id):
            await ExecutionService.start_execution_part(
                call_id=call_id,
                conversation_id=conversation_id,
                tool_name="test_tool",
                part_type="tool_request",
                input_data={},
                parent_call_id=None,
                root_call_id=call_id,
                seq=0,
            )

            from agentflow_core.models.executable import ExecutionMetrics

            await ExecutionService.log_execution_metrics(
                call_id=call_id,
                conversation_id=conversation_id,
                execution_type=ExecutionType.TOOL,
                metrics=ExecutionMetrics(
                    total_tokens=100,
                    input_tokens=50,
                    output_tokens=50,
                    total_cost=0.01,
                    llm_calls=1,
                    models_used=["gpt-4o-mini"],
                ),
            )

        deleted = await ConversationService.delete_conversation(conversation_id)
        assert deleted is True

        # The conversation is gone, but the audit row survives with a nulled link.
        assert await ConversationService.get_conversation(conversation_id) is None
        surviving = await ExecutionService.get_execution_metrics(call_id)
        assert len(surviving) == 1
        assert surviving[0].conversation_id is None
        assert surviving[0].total_tokens == 100
        assert surviving[0].total_cost == Decimal("0.01")

    async def test_execution_metrics_written_after_conversation_delete_are_kept_unlinked(
        self, writer_principal: AuthenticatedPrincipal
    ):
        """A call still finishing when its chat is deleted keeps its spend row, unlinked like pre-delete rows."""
        from agentflow_core.models.executable import ExecutionMetrics

        call_id = f"call-{uuid.uuid4().hex[:8]}"
        conversation = await ConversationService.create_conversation(owner_user_id=writer_principal.user_id)
        assert await ConversationService.delete_conversation(conversation.id) is True

        recorded = await ExecutionService.log_execution_metrics(
            call_id=call_id,
            conversation_id=conversation.id,
            execution_type=ExecutionType.AGENT,
            metrics=ExecutionMetrics(total_tokens=100, input_tokens=60, output_tokens=40, total_cost=0.02, llm_calls=1),
        )

        assert recorded is not None and recorded.conversation_id is None
        surviving = await ExecutionService.get_execution_metrics(call_id)
        assert [(row.conversation_id, row.total_tokens, row.total_cost) for row in surviving] == [
            (None, 100, Decimal("0.02"))
        ]

    async def test_list_and_search(self):
        """Test listing and searching conversations."""
        db = await get_database()
        test_agent = await AgentCatalogStore(db).create_agent(_build_test_agent_config("ConversationSearchAgent"))
        # Create multiple test conversations
        conv_ids = []
        try:
            for i in range(3):
                conv = await ConversationService.create_conversation(
                    title=f"Search Test {i}",
                    agent_id=test_agent.id,
                    owner_user_id="test-user-a",
                )
                conv_ids.append(conv.id)

            conv_other = await ConversationService.create_conversation(
                title="Search Test Other User",
                agent_id=test_agent.id,
                owner_user_id="test-user-b",
            )
            conv_ids.append(conv_other.id)

            # Test list
            conversations = await ConversationService.list_conversations(limit=10)
            assert len(conversations) >= 3

            # Test search
            search_results = await ConversationService.search_conversations("Search Test", limit=10)
            assert len(search_results) >= 4

            # Test user-scoped search
            scoped_results = await ConversationService.search_conversations(
                "Search Test",
                limit=10,
                user_id="test-user-a",
            )
            assert len(scoped_results) >= 3
            assert all(conv.owner_user_id == "test-user-a" for conv in scoped_results)

        finally:
            for conv_id in conv_ids:
                await ConversationService.delete_conversation(conv_id)
            await AgentCatalogStore(db).delete_agent(test_agent.id)

    async def test_database_url_is_required_when_database_is_unconfigured(self, monkeypatch):
        """An entirely unconfigured endpoint must fail before opening a connection."""
        from agentflow_core.database_endpoint import DatabaseEndpoint

        for key in (
            "DATABASE_URL",
            "AURORA_ENDPOINT",
            "AURORA_USERNAME",
            "AURORA_PASSWORD",
            "POSTGRES_HOST",
            "POSTGRES_USER",
            "POSTGRES_PASSWORD",
        ):
            monkeypatch.delenv(key, raising=False)
        with pytest.raises(RuntimeError, match="DATABASE_URL or complete AURORA_.* or POSTGRES_.*"):
            DatabaseEndpoint.from_env()
