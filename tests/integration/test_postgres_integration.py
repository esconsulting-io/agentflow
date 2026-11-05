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
import os
import uuid

import pytest

from framework.context.tool_context import clear_context
from framework.database.connection import get_database
from framework.identity.principal import AuthenticatedPrincipal
from framework.models.agent_models import AgentConfig
from framework.models.enums import ExecutionType
from framework.services.agent_chat_runtime import settle_conversation_run
from framework.services.conversation_service import ConversationService
from framework.services.execution_service import ExecutionService
from framework.services.response_write_fences import bind_response_root, standalone_conversation_writer
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture


@pytest.fixture
async def writer_principal(requires_database: str) -> AsyncIterator[AuthenticatedPrincipal]:  # noqa: ARG001 - database gate
    clear_context()
    principal = set_full_context_fixture(
        bearer_token=None,
        tenant_id=os.environ["TENANT"],
        user_id=canonical_test_user_id(f"postgres-writer-{uuid.uuid4().hex}"),
    )
    try:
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


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _build_test_agent_config(name_prefix: str = "TestIntegrationAgent") -> AgentConfig:
    suffix = uuid.uuid4().hex[:8]
    return AgentConfig(
        id=f"test-agent-{suffix}",
        name=f"{name_prefix}-{suffix}",
        description="Agent for integration testing",
        icon="test",
        sub_agent_count=0,
        llm_config={"model": "openai/gpt-5.4-mini", "temperature": 0.7},
        created_at=_utc_now_naive(),
        updated_at=_utc_now_naive(),
        is_active=True,
    )


@pytest.mark.integration
@pytest.mark.usefixtures("requires_database")
class TestPostgreSQLIntegration:
    """Integration tests for PostgreSQL database functionality."""

    @pytest.mark.asyncio
    async def test_agent_persistence_crud(self):
        """Test complete agent CRUD operations using direct database calls."""
        db = await get_database()

        # Create test agent
        test_agent = _build_test_agent_config()

        # Test create
        saved_agent = await db.create_agent(test_agent)
        assert saved_agent is not None
        assert saved_agent.id == test_agent.id

        # Test retrieve by ID
        retrieved = await db.get_agent(test_agent.id)
        assert retrieved is not None
        assert retrieved.name == test_agent.name
        assert retrieved.id == test_agent.id

        # Test retrieve by name
        retrieved_by_name = await db.get_agent_by_name(test_agent.name)
        assert retrieved_by_name is not None
        assert retrieved_by_name.id == test_agent.id

        # Test update
        updates = {"description": "Updated description"}
        updated_agent = await db.update_agent(test_agent.id, updates)
        assert updated_agent is not None
        assert updated_agent.description == "Updated description"

        # Cleanup
        await db.delete_agent(test_agent.id)

    @pytest.mark.asyncio
    async def test_conversation_flow(self, writer_principal: AuthenticatedPrincipal):
        """Test complete conversation creation and message flow."""
        db = await get_database()
        test_agent = await db.create_agent(_build_test_agent_config("ConversationFlowAgent"))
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

            # Get conversation stats
            stats = await ConversationService.get_conversation_stats(conversation_id)
            assert stats["message_count"] == 2
            assert "user" in stats["role_counts"]
            assert "agent_text" in stats["role_counts"]

            # Cleanup
            deleted = await ConversationService.delete_conversation(conversation_id)
            conversation_id = None
            assert deleted is True
        finally:
            if conversation_id is not None:
                await ConversationService.delete_conversation(conversation_id)
            await db.delete_agent(test_agent.id)

    @pytest.mark.asyncio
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
            parts = await db.get_parts_by_call_id(call_id)
            assert len(parts) == 2
            request_part = next(p for p in parts if p.part_type == "tool_request")
            response_part = next(p for p in parts if p.part_type == "tool_response")
            assert request_part.tool_name == "test_tool"
            assert request_part.seq == 0
            assert response_part.seq == 1

        # Cleanup
        await ConversationService.delete_conversation(conversation_id)

    @pytest.mark.asyncio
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
            from framework.models.executable import ExecutionMetrics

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
            assert metric_data.total_cost == 0.01

            # Get metrics for call
            call_metrics = await ExecutionService.get_execution_metrics(call_id)
            assert len(call_metrics) == 1
            assert call_metrics[0].total_tokens == 100

            # Get conversation metrics summary
            summary = await ExecutionService.get_conversation_metrics_summary(conversation_id)
            assert summary["total_tokens"] == 100
            assert summary["total_cost"] == 0.01

        # Cleanup
        await ConversationService.delete_conversation(conversation_id)

    @pytest.mark.asyncio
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

            from framework.models.executable import ExecutionMetrics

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
        assert surviving[0].total_cost == 0.01

    @pytest.mark.asyncio
    async def test_list_and_search(self):
        """Test listing and searching conversations."""
        db = await get_database()
        test_agent = await db.create_agent(_build_test_agent_config("ConversationSearchAgent"))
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
            await db.delete_agent(test_agent.id)

    @pytest.mark.asyncio
    async def test_database_url_is_required_when_database_is_unconfigured(self):
        """Database access should fail loudly when no PostgreSQL DSN is configured."""
        import framework.database.connection as conn_module

        original_url = os.environ.get("DATABASE_URL")
        original_tenant = os.environ.get("TENANT")
        original_aurora = {
            key: os.environ.get(key) for key in ("AURORA_ENDPOINT", "AURORA_USERNAME", "AURORA_PASSWORD")
        }

        try:
            await conn_module.close_database()
            os.environ.pop("DATABASE_URL", None)
            os.environ.pop("AURORA_ENDPOINT", None)
            os.environ.pop("AURORA_USERNAME", None)
            os.environ.pop("AURORA_PASSWORD", None)
            os.environ["TENANT"] = original_tenant or "testtenant"

            with pytest.raises(RuntimeError, match="DATABASE_URL environment variable is required"):
                await get_database()

        finally:
            if original_url is not None:
                os.environ["DATABASE_URL"] = original_url
            else:
                os.environ.pop("DATABASE_URL", None)
            if original_tenant is not None:
                os.environ["TENANT"] = original_tenant
            else:
                os.environ.pop("TENANT", None)
            for key, value in original_aurora.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            await conn_module.close_database()
