"""
Integration tests for PostgreSQL database backend.

These tests validate the complete PostgreSQL integration including:
- Database connection and initialization
- Agent persistence and retrieval
- Conversation and message storage
- Tool call tracking
- Execution metrics
"""

import os
import uuid
from datetime import datetime

import pytest

from framework.database.connection import get_database, is_database_configured
from framework.models.agent_models import AgentConfig
from framework.models.enums import ExecutionType, MessageRole
from framework.services.agent_persistence_service import AgentPersistenceService
from framework.services.conversation_service import ConversationService
from framework.services.execution_service import ExecutionService


@pytest.mark.integration
@pytest.mark.slow
@pytest.mark.skipif(not is_database_configured(), reason="DATABASE_URL not set")
class TestPostgreSQLIntegration:
    """Integration tests for PostgreSQL database functionality."""

    @pytest.mark.asyncio
    async def test_database_connection(self):
        """Test basic database connection and health check."""
        db = await get_database()
        assert db is not None, "Database should be initialized"

        health = await db.health_check()
        assert health is True, "Database should be healthy"

    @pytest.mark.asyncio
    async def test_agent_persistence_crud(self):
        """Test complete agent CRUD operations."""
        # Create test agent
        test_agent = AgentConfig(
            agent_id=f"test-agent-{uuid.uuid4().hex[:8]}",
            name="TestIntegrationAgent",
            description="Agent for integration testing",
            icon="test",
            tool_count=0,
            sub_agent_count=0,
            llm_config={"model": "gpt-4o-mini", "temperature": 0.7},
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
            is_active=True,
        )

        # Test create
        saved = await AgentPersistenceService.save_agent_to_database(test_agent)
        assert saved is True

        # Test retrieve by ID
        retrieved = await AgentPersistenceService.get_agent_from_database(test_agent.agent_id)
        assert retrieved is not None
        assert retrieved.name == "TestIntegrationAgent"
        assert retrieved.agent_id == test_agent.agent_id

        # Test retrieve by name
        retrieved_by_name = await AgentPersistenceService.get_agent_by_name("TestIntegrationAgent")
        assert retrieved_by_name is not None
        assert retrieved_by_name.agent_id == test_agent.agent_id

        # Test update
        updates = {"description": "Updated description", "tool_count": 5}
        updated = await AgentPersistenceService.update_agent_in_database(test_agent.agent_id, updates)
        assert updated is True

        # Verify update
        updated_agent = await AgentPersistenceService.get_agent_from_database(test_agent.agent_id)
        assert updated_agent.description == "Updated description"
        assert updated_agent.tool_count == 5

        # Cleanup
        db = await get_database()
        await db.delete_agent(test_agent.agent_id)

    @pytest.mark.asyncio
    async def test_conversation_flow(self):
        """Test complete conversation creation and message flow."""
        conversation_id = f"test-conv-{uuid.uuid4().hex[:8]}"

        # Create conversation
        conversation = await ConversationService.create_conversation(
            conversation_id=conversation_id,
            title="Test Conversation",
            agent_id="master-agent-001",
        )

        assert conversation is not None
        assert conversation.conversation_id == conversation_id
        assert conversation.title == "Test Conversation"

        # Add user message
        user_msg = await ConversationService.add_user_message(
            conversation_id=conversation_id, content="Hello, this is a test message"
        )

        assert user_msg is not None
        assert user_msg.role == MessageRole.USER
        assert user_msg.content == "Hello, this is a test message"

        # Add assistant message
        assistant_msg = await ConversationService.add_assistant_message(
            conversation_id=conversation_id,
            content="Hello! I'm here to help with your test.",
        )

        assert assistant_msg is not None
        assert assistant_msg.role == MessageRole.ASSISTANT

        # Get conversation messages
        messages = await ConversationService.get_conversation_messages(conversation_id)

        assert len(messages) == 2
        assert messages[0].role == MessageRole.USER
        assert messages[1].role == MessageRole.ASSISTANT

        # Update conversation title
        updated_conv = await ConversationService.update_conversation(conversation_id, title="Updated Test Conversation")

        assert updated_conv is not None
        assert updated_conv.title == "Updated Test Conversation"

        # Get conversation stats
        stats = await ConversationService.get_conversation_stats(conversation_id)
        assert stats["message_count"] == 2
        assert "user" in stats["role_counts"]
        assert "assistant" in stats["role_counts"]

        # Cleanup
        deleted = await ConversationService.delete_conversation(conversation_id)
        assert deleted is True

    @pytest.mark.asyncio
    async def test_tool_execution_tracking(self):
        """Test tool execution tracking and metrics."""
        conversation_id = f"test-conv-{uuid.uuid4().hex[:8]}"
        call_id = f"call-{uuid.uuid4().hex[:8]}"

        # Create conversation first
        await ConversationService.create_conversation(conversation_id=conversation_id, title="Tool Test")

        # Start execution
        tool_call = await ExecutionService.start_execution(
            call_id=call_id,
            conversation_id=conversation_id,
            tool_name="test_tool",
            execution_type=ExecutionType.TOOL,
            input_data={"param": "value"},
        )

        assert tool_call is not None
        assert tool_call.call_id == call_id
        assert tool_call.status == "running"

        # Complete execution
        completed = await ExecutionService.complete_execution(
            call_id=call_id, output_data={"result": "success"}, status="completed"
        )

        assert completed is not None
        assert completed.status == "completed"
        assert completed.output_data == {"result": "success"}
        assert completed.duration_ms is not None

        # Get execution
        retrieved = await ExecutionService.get_execution(call_id)
        assert retrieved is not None
        assert retrieved.tool_name == "test_tool"

        # Cleanup
        await ConversationService.delete_conversation(conversation_id)

    @pytest.mark.asyncio
    async def test_execution_metrics(self):
        """Test execution metrics logging and retrieval."""
        conversation_id = f"test-conv-{uuid.uuid4().hex[:8]}"
        call_id = f"call-{uuid.uuid4().hex[:8]}"

        # Create conversation and execution
        await ConversationService.create_conversation(conversation_id=conversation_id)
        await ExecutionService.start_execution(
            call_id=call_id,
            conversation_id=conversation_id,
            tool_name="test_tool",
            execution_type=ExecutionType.TOOL,
            input_data={},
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
    async def test_default_agent_creation(self):
        """Test default agent creation and persistence."""
        # Create default agent
        default_agent = await AgentPersistenceService.create_default_agent()

        assert default_agent is not None
        assert default_agent.name == "MasterAgent"
        assert default_agent.agent_id is not None
        assert default_agent.is_active is True

        # Verify it has expected capabilities
        assert default_agent.enable_planning is True
        assert default_agent.enable_reasoning is True
        assert default_agent.enable_reflection is True
        assert default_agent.enable_retrieval is True

    @pytest.mark.asyncio
    async def test_list_and_search(self):
        """Test listing and searching conversations."""
        # Create multiple test conversations
        conv_ids = []
        for i in range(3):
            conv_id = f"test-search-{i}-{uuid.uuid4().hex[:6]}"
            await ConversationService.create_conversation(
                conversation_id=conv_id, title=f"Search Test {i}", agent_id="test-agent"
            )
            conv_ids.append(conv_id)

        # Test list
        conversations = await ConversationService.list_conversations(limit=10)
        assert len(conversations) >= 3

        # Test search
        search_results = await ConversationService.search_conversations("Search Test", limit=10)
        assert len(search_results) >= 3

        # Cleanup
        for conv_id in conv_ids:
            await ConversationService.delete_conversation(conv_id)

    @pytest.mark.asyncio
    async def test_graceful_degradation_without_database(self):
        """Test that system works when DATABASE_URL is not set."""
        # Save current DATABASE_URL
        original_url = os.environ.get("DATABASE_URL")

        try:
            # Temporarily unset DATABASE_URL
            if "DATABASE_URL" in os.environ:
                del os.environ["DATABASE_URL"]

            # Test that database functions return None or empty gracefully
            # Reset global instance
            import framework.database.connection as conn_module
            from framework.database.connection import get_database

            conn_module._database_instance = None

            db = await get_database()
            assert db is None, "Database should be None when URL not set"

            # Test that services handle None gracefully
            agents = await AgentPersistenceService.load_agents_from_database()
            assert agents == [], "Should return empty list when DB not configured"

        finally:
            # Restore DATABASE_URL
            if original_url:
                os.environ["DATABASE_URL"] = original_url

            # Reset database instance
            import framework.database.connection as conn_module

            conn_module._database_instance = None
