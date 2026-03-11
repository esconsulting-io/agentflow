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
from datetime import datetime, timezone

import pytest

from framework.database.connection import get_database
from framework.models.agent_models import AgentConfig
from framework.models.enums import ExecutionType
from framework.services.conversation_service import ConversationService
from framework.services.execution_service import ExecutionService


@pytest.mark.integration
@pytest.mark.slow
@pytest.mark.skipif(
    not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
    reason="DATABASE_URL or TENANT not set",
)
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
        """Test complete agent CRUD operations using direct database calls."""
        db = await get_database()
        
        # Create test agent
        test_agent = AgentConfig(
            agent_id=f"test-agent-{uuid.uuid4().hex[:8]}",
            name="TestIntegrationAgent",
            description="Agent for integration testing",
            icon="test",
            tool_count=0,
            sub_agent_count=0,
            llm_config={"model": "gpt-4o-mini", "temperature": 0.7},
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            is_active=True,
        )

        # Test create
        saved_agent = await db.create_agent(test_agent)
        assert saved_agent is not None
        assert saved_agent.agent_id == test_agent.agent_id

        # Test retrieve by ID
        retrieved = await db.get_agent(test_agent.agent_id)
        assert retrieved is not None
        assert retrieved.name == "TestIntegrationAgent"
        assert retrieved.agent_id == test_agent.agent_id

        # Test retrieve by name
        retrieved_by_name = await db.get_agent_by_name("TestIntegrationAgent")
        assert retrieved_by_name is not None
        assert retrieved_by_name.agent_id == test_agent.agent_id

        # Test update
        updates = {"description": "Updated description", "tool_count": 5}
        updated_agent = await db.update_agent(test_agent.agent_id, updates)
        assert updated_agent is not None
        assert updated_agent.description == "Updated description"
        assert updated_agent.tool_count == 5

        # Cleanup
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

        # Add user message part
        user_part = await ConversationService.add_user_message_part(
            conversation_id=conversation_id, content="Hello, this is a test message", seq=0
        )

        assert user_part is not None
        assert user_part.part_type == "user"
        assert user_part.content == "Hello, this is a test message"

        # Add agent text segment
        agent_part = await ExecutionService.record_text_segment(
            conversation_id=conversation_id,
            call_id=f"call-{uuid.uuid4().hex[:8]}",
            parent_call_id=None,
            root_call_id=None,
            content="Hello! I'm here to help with your test.",
            seq=1,
        )

        assert agent_part is not None
        assert agent_part.part_type == "agent"

        # Get conversation parts
        parts = await ConversationService.get_conversation_parts(conversation_id)

        assert len(parts) == 2
        assert parts[0].part_type == "user"
        assert parts[1].part_type == "agent"

        # Update conversation title
        updated_conv = await ConversationService.update_conversation(conversation_id, title="Updated Test Conversation")

        assert updated_conv is not None
        assert updated_conv.title == "Updated Test Conversation"

        # Get conversation stats
        stats = await ConversationService.get_conversation_stats(conversation_id)
        assert stats["message_count"] == 2
        assert "user" in stats["role_counts"]
        assert "agent" in stats["role_counts"]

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
            part_id=call_id,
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
        request_part = next(p for p in parts if p.part_id == call_id)
        response_part = next(p for p in parts if p.part_id == f"{call_id}__response")
        assert request_part.tool_name == "test_tool"
        assert request_part.seq == 0
        assert response_part.seq == 1

        # Cleanup
        await ConversationService.delete_conversation(conversation_id)

    @pytest.mark.asyncio
    async def test_execution_metrics(self):
        """Test execution metrics logging and retrieval."""
        conversation_id = f"test-conv-{uuid.uuid4().hex[:8]}"
        call_id = f"call-{uuid.uuid4().hex[:8]}"

        # Create conversation and execution
        await ConversationService.create_conversation(conversation_id=conversation_id)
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
                conversation_id=conv_id,
                title=f"Search Test {i}",
                agent_id="test-agent",
                user_id="test-user-a",
            )
            conv_ids.append(conv_id)

        conv_other_user = f"test-search-other-{uuid.uuid4().hex[:6]}"
        await ConversationService.create_conversation(
            conversation_id=conv_other_user,
            title="Search Test Other User",
            agent_id="test-agent",
            user_id="test-user-b",
        )
        conv_ids.append(conv_other_user)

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
        assert all(conv.user_id == "test-user-a" for conv in scoped_results)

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
