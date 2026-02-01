#!/usr/bin/env python3
"""
Real Test Data Factory

This factory creates ACTUAL test data that can be used across integration tests.
No fake IDs, no mock responses - real data that tests real business logic.

Following our own guidelines:
- ✅ Creates real data for testing workflows
- ✅ Supports actual business logic validation
- ✅ Enables regression detection
- ❌ No fake hardcoded IDs
- ❌ No trivial mock data
"""

import asyncio
import os
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

from framework import tool
from framework.agents.agent import Agent
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.models.approval_models import (
    ApprovalConfig,
    ApprovalRequest,
    RiskLevel,
)
from framework.services.approval_manager import ApprovalManager
from framework.services import ServiceRegistry
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class RealTestDataFactory:
    """Creates actual, functional test data for integration testing."""

    @staticmethod
    def create_unique_id(prefix: str = "test") -> str:
        """Create unique ID for test data to avoid collisions."""
        return f"{prefix}_{int(time.time())}_{uuid.uuid4().hex[:8]}"

    @staticmethod
    async def create_real_agent_with_tools(agent_name: str | None = None) -> Agent:
        """
        Create a REAL agent with REAL working tools.

        This agent can actually execute tools and be tested for real behavior.
        """
        if not agent_name:
            agent_name = RealTestDataFactory.create_unique_id("TestAgent")

        agent = Agent(
            name=agent_name,
            description=f"Real test agent created at {datetime.now(timezone.utc)}",
            enable_planning=True,
            enable_retrieval=True,
        )

        # Create REAL tools that actually work
        @tool(name="test_calculator")
        async def calculator(a: int, b: int, operation: str = "add") -> int:
            """A real calculator tool for testing."""
            if operation == "add":
                return a + b
            elif operation == "multiply":
                return a * b
            elif operation == "subtract":
                return a - b
            else:
                raise ValueError(f"Unknown operation: {operation}")

        @tool(name="test_file_reader")
        async def file_reader(file_path: str) -> str:
            """A real file reading tool for testing."""
            if not os.path.exists(file_path):
                raise FileNotFoundError(f"File not found: {file_path}")

            with open(file_path, "r") as f:
                content = f.read()

            return f"File content ({len(content)} chars): {content[:100]}..."

        # Create unique tool copies to avoid ID conflicts
        from tests.conftest import create_unique_tool_copy

        calculator_tool = create_unique_tool_copy(calculator)
        file_reader_tool = create_unique_tool_copy(file_reader)

        # Register tools with agent
        agent.register_tool(calculator_tool)
        agent.register_tool(file_reader_tool)

        logger.info(f"Created real test agent '{agent_name}' with working tools")
        return agent

    @staticmethod
    async def create_agent_with_restricted_tool(agent_name: str | None = None) -> Agent:
        """
        Create agent with a tool that requires approval.

        This enables testing of REAL approval workflows.
        """
        if not agent_name:
            agent_name = RealTestDataFactory.create_unique_id("RestrictedAgent")

        agent = Agent(name=agent_name, description="Agent with restricted tools")

        @tool(name="delete_file", requires_approval=True)
        async def delete_file(file_path: str) -> str:
            """A restricted tool that requires approval."""
            if os.path.exists(file_path):
                os.remove(file_path)
                return f"Deleted file: {file_path}"
            else:
                return f"File not found: {file_path}"

        @tool(name="restricted_action", requires_approval=True)
        async def restricted_action(action_type: str, data: Any) -> str:
            """A generic restricted action for testing approval workflows."""
            return f"Executed restricted action '{action_type}' with data: {data}"

        # Create unique tool copies
        from tests.conftest import create_unique_tool_copy

        delete_file_tool = create_unique_tool_copy(delete_file)
        restricted_action_tool = create_unique_tool_copy(restricted_action)

        agent.register_tool(delete_file_tool)
        agent.register_tool(restricted_action_tool)

        logger.info(f"Created agent '{agent_name}' with restricted tools requiring approval")
        return agent

    @staticmethod
    async def create_real_approval_request(
        tool_name: str = "test_restricted_tool", agent_name: str | None = None, risk_level: RiskLevel = RiskLevel.MEDIUM
    ) -> ApprovalRequest:
        """
        Create a REAL approval request that can be processed by the approval system.

        This creates actual approvals that can be approved/denied for testing workflows.
        """
        if not agent_name:
            agent_name = RealTestDataFactory.create_unique_id("TestAgent")

        request = ApprovalRequest(
            tool_id=RealTestDataFactory.create_unique_id("tool"),
            tool_name=tool_name,
            arguments={"test_param": "test_value", "file_path": "/tmp/test_file.txt"},
            description=f"Test approval request for {tool_name}",
            risk_level=risk_level,
            conversation_id=RealTestDataFactory.create_unique_id("conv"),
            user_id="test_user",
            agent_name=agent_name,
            call_id=RealTestDataFactory.create_unique_id("call"),
            session_id=RealTestDataFactory.create_unique_id("session"),
            timeout_seconds=300,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

        logger.info(f"Created real approval request {request.id} for tool '{tool_name}'")
        return request

    @staticmethod
    async def create_real_knowledge_base(kb_name: str | None = None) -> KnowledgeBase:
        """
        Create a REAL knowledge base with ACTUAL documents.

        This KB can be searched and will return real results for testing.
        """
        if not kb_name:
            kb_name = RealTestDataFactory.create_unique_id("TestKB")

        # Create temporary directory for test documents
        temp_dir = tempfile.mkdtemp(prefix="test_kb_")

        # Create real test documents with meaningful content
        documents = {
            "company_policy.txt": """
                Company Data Protection Policy

                1. All sensitive data must be encrypted at rest
                2. File deletions require manager approval
                3. External API access requires security review
                4. Customer data cannot be shared without consent

                Last updated: 2024-01-01
            """,
            "technical_guide.txt": """
                Technical Implementation Guide

                Database Connection:
                - Use connection pooling
                - Implement retry logic
                - Monitor connection health

                API Best Practices:
                - Validate all inputs
                - Use rate limiting
                - Log all requests

                Security Requirements:
                - Enable TLS 1.3
                - Implement RBAC
                - Regular security audits
            """,
            "troubleshooting.txt": """
                Common Issues and Solutions

                Issue: Database connection timeout
                Solution: Check network connectivity and increase timeout

                Issue: High memory usage
                Solution: Review memory allocation and garbage collection

                Issue: Slow API responses
                Solution: Add caching layer and optimize queries
            """,
        }

        # Write documents to temporary files
        document_paths = []
        for filename, content in documents.items():
            file_path = os.path.join(temp_dir, filename)
            with open(file_path, "w") as f:
                f.write(content.strip())
            document_paths.append(file_path)

        # Create knowledge base with real documents
        kb = KnowledgeBase(
            name=kb_name,
            description=f"Real test knowledge base created at {datetime.now(timezone.utc)}",
            source_paths=document_paths,
            search_type="semantic",
            chunk_size=200,
            chunk_overlap=50,
        )

        # Initialize the knowledge base
        await kb.initialize()

        logger.info(f"Created real knowledge base '{kb_name}' with {len(documents)} documents")
        return kb

    @staticmethod
    async def create_test_files(count: int = 3, base_dir: str | None = None) -> List[str]:
        """
        Create REAL test files that can be used for file operations testing.

        Returns list of actual file paths that exist on disk.
        """
        if not base_dir:
            base_dir = tempfile.mkdtemp(prefix="test_files_")

        file_paths = []
        for i in range(count):
            filename = f"test_file_{i}_{int(time.time())}.txt"
            file_path = os.path.join(base_dir, filename)

            content = f"""
Test file {i}
Created: {datetime.now(timezone.utc)}
Content: This is test file number {i} with some meaningful content.
Size: {len(f"Test file content {i}")} characters
            """.strip()

            with open(file_path, "w") as f:
                f.write(content)

            file_paths.append(file_path)

        logger.info(f"Created {count} real test files in {base_dir}")
        return file_paths

    @staticmethod
    async def create_approval_manager_with_config(
        timeout_seconds: int = 60, auto_approve_after_success: int = 0
    ) -> ApprovalManager:
        """
        Create a REAL approval manager with specific configuration.

        This manager can process real approval requests for testing.
        """
        config = ApprovalConfig(
            enabled=True,
            timeout_seconds=timeout_seconds,
            auto_approve_after_success=auto_approve_after_success,
            escalate_on_timeout=False,
            require_reason_on_denial=True,
        )

        manager = ApprovalManager()
        manager.default_config = config

        logger.info(f"Created real approval manager with {timeout_seconds}s timeout")
        return manager

    @staticmethod
    async def setup_complete_test_environment() -> Dict[str, Any]:
        """
        Set up a complete test environment with all real components.

        This creates a fully functional test environment for integration testing.
        """
        # Create real agent with tools
        agent = await RealTestDataFactory.create_real_agent_with_tools()

        # Create agent with restricted tools
        restricted_agent = await RealTestDataFactory.create_agent_with_restricted_tool()

        # Create knowledge base
        kb = await RealTestDataFactory.create_real_knowledge_base()

        # Create approval manager
        approval_manager = await RealTestDataFactory.create_approval_manager_with_config()

        # Create test files
        test_files = await RealTestDataFactory.create_test_files(count=3)

        # Register services (if not already registered)
        if not ServiceRegistry.has("approval_manager"):
            ServiceRegistry.register("approval_manager", approval_manager)

        environment = {
            "agent": agent,
            "restricted_agent": restricted_agent,
            "knowledge_base": kb,
            "approval_manager": approval_manager,
            "test_files": test_files,
            "temp_dirs": [os.path.dirname(test_files[0])],
        }

        logger.info("Set up complete test environment with all real components")
        return environment

    @staticmethod
    async def cleanup_test_environment(environment: Dict[str, Any]) -> None:
        """
        Clean up test environment resources.

        This ensures no test data leaks between test runs.
        """
        # Clean up test files
        if "test_files" in environment:
            for file_path in environment["test_files"]:
                try:
                    if os.path.exists(file_path):
                        os.remove(file_path)
                except Exception as e:
                    logger.warning(f"Failed to clean up test file {file_path}: {e}")

        # Clean up temporary directories
        if "temp_dirs" in environment:
            for temp_dir in environment["temp_dirs"]:
                try:
                    if os.path.exists(temp_dir):
                        import shutil

                        shutil.rmtree(temp_dir)
                except Exception as e:
                    logger.warning(f"Failed to clean up temp directory {temp_dir}: {e}")

        # Clean up knowledge base resources
        if "knowledge_base" in environment:
            try:
                kb = environment["knowledge_base"]
                # Clean up KB resources if it has cleanup method
                if hasattr(kb, "cleanup"):
                    await kb.cleanup()
            except Exception as e:
                logger.warning(f"Failed to clean up knowledge base: {e}")

        logger.info("Cleaned up test environment resources")


class TestDataValidator:
    """Validates that test data is real and meaningful, not fake."""

    @staticmethod
    def validate_approval_request(request: ApprovalRequest) -> bool:
        """Validate that approval request contains real data."""
        # Check that IDs are not fake hardcoded values
        fake_patterns = ["test-123", "fake-", "mock-", "dummy-"]
        for fake_pattern in fake_patterns:
            if any(fake_pattern in str(getattr(request, field, "")) for field in request.model_fields):
                raise ValueError(f"Approval request contains fake data with pattern '{fake_pattern}'")

        # Check that timestamps are recent (within last hour)
        if request.timestamp < datetime.now(timezone.utc) - timedelta(hours=1):
            raise ValueError("Approval request timestamp is too old - not real test data")

        # Check that arguments contain meaningful data
        if not request.arguments or len(request.arguments) == 0:
            raise ValueError("Approval request has empty arguments - not real test data")

        return True

    @staticmethod
    def validate_agent(agent: Agent) -> bool:
        """Validate that agent is real and functional."""
        # Agent should have a meaningful name (not hardcoded fake)
        fake_patterns = ["TestAgent123", "FakeAgent", "MockAgent"]
        if agent.name in fake_patterns:
            raise ValueError(f"Agent has fake hardcoded name: {agent.name}")

        # Agent should have real tools registered
        tools = agent.list_tools()
        if not tools or len(tools) == 0:
            raise ValueError("Agent has no tools registered - not a real functional agent")

        return True

    @staticmethod
    def validate_knowledge_base(kb: KnowledgeBase) -> bool:
        """Validate that knowledge base contains real content."""
        # KB should have meaningful content, not empty/fake
        if not hasattr(kb, "source_paths") or not kb.source_paths:
            raise ValueError("Knowledge base has no source paths - not real data")

        # Check that source files actually exist
        for path in kb.source_paths:
            if not os.path.exists(path):
                raise ValueError(f"Knowledge base source file does not exist: {path}")

        return True


# Export the factory for use in tests
__all__ = ["RealTestDataFactory", "TestDataValidator"]
