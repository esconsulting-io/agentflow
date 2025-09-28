#!/usr/bin/env python3
"""
Test Data Factory Self-Validation

This tests that our RealTestDataFactory actually creates REAL, meaningful test data
and validates that we're following our own guidelines.

This is a meta-test that ensures we're not creating more useless tests.
"""

import asyncio
import os
from datetime import datetime, timedelta

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.fast,
]

from tests.utils.real_data_factory import RealTestDataFactory, TestDataValidator


class TestRealDataFactoryValidation:
    """Validate that our test data factory creates REAL data, not fake."""

    async def test_real_approval_request_creation(self):
        """Validate that approval requests contain real data."""

        request = await RealTestDataFactory.create_real_approval_request(
            tool_name="test_validation_tool"
        )

        # ✅ Following our guidelines: Test with real data
        assert request is not None
        assert len(request.id) > 10  # Real UUID, not "test-123"
        assert request.tool_name == "test_validation_tool"
        assert request.timestamp > datetime.utcnow() - timedelta(minutes=1)  # Recent
        assert len(request.arguments) > 0  # Has real arguments

        # ✅ Validate using our own validator
        assert TestDataValidator.validate_approval_request(request) is True

    async def test_real_agent_creation(self):
        """Validate that agents are real and functional."""

        agent = await RealTestDataFactory.create_real_agent_with_tools()

        # ✅ Real agent with meaningful name (not hardcoded)
        assert agent is not None
        assert "TestAgent" in agent.name
        assert len(agent.name) > 10  # Contains timestamp/UUID, not just "TestAgent"

        # ✅ Agent should have real, working tools
        tools = agent.list_tools()
        assert len(tools) >= 2  # Should have calculator and file_reader
        assert "test_calculator" in tools
        assert "test_file_reader" in tools

        # ✅ Validate using our own validator
        assert TestDataValidator.validate_agent(agent) is True

    async def test_real_knowledge_base_creation(self):
        """Validate that knowledge bases contain real documents."""

        kb = await RealTestDataFactory.create_real_knowledge_base()

        # ✅ Real KB with actual content
        assert kb is not None
        assert "TestKB" in kb.name
        assert len(kb.name) > 6  # Contains timestamp/UUID

        # ✅ Should have real source documents that exist
        assert hasattr(kb, 'source_paths')
        assert len(kb.source_paths) >= 3  # company_policy, technical_guide, troubleshooting

        for path in kb.source_paths:
            assert os.path.exists(path), f"Source file should exist: {path}"

            # Check that files have real content (not empty/fake)
            with open(path, 'r') as f:
                content = f.read()
                assert len(content) > 50, f"File should have meaningful content: {path}"

        # ✅ Validate using our own validator
        assert TestDataValidator.validate_knowledge_base(kb) is True

    async def test_real_test_files_creation(self):
        """Validate that test files are real files on disk."""

        test_files = await RealTestDataFactory.create_test_files(count=3)

        # ✅ Real files that exist on disk
        assert len(test_files) == 3

        for file_path in test_files:
            assert os.path.exists(file_path), f"Test file should exist: {file_path}"

            # Check file has real content
            with open(file_path, 'r') as f:
                content = f.read()
                assert len(content) > 20, "Test file should have meaningful content"
                assert "Test file" in content, "Should contain expected content"

        # Cleanup test files
        for file_path in test_files:
            if os.path.exists(file_path):
                os.remove(file_path)

    async def test_complete_environment_setup(self):
        """Validate that complete environment has all real components."""

        env = await RealTestDataFactory.setup_complete_test_environment()

        try:
            # ✅ Environment should have all required components
            required_components = [
                "agent", "restricted_agent", "knowledge_base",
                "approval_manager", "test_files"
            ]

            for component in required_components:
                assert component in env, f"Environment missing component: {component}"
                assert env[component] is not None, f"Component should not be None: {component}"

            # ✅ Validate each component is real
            TestDataValidator.validate_agent(env["agent"])
            TestDataValidator.validate_agent(env["restricted_agent"])
            TestDataValidator.validate_knowledge_base(env["knowledge_base"])

            # ✅ Test files should exist
            for file_path in env["test_files"]:
                assert os.path.exists(file_path)

        finally:
            # ✅ Always cleanup
            await RealTestDataFactory.cleanup_test_environment(env)

    async def test_data_validator_catches_fake_data(self):
        """Test that our validator actually catches fake/bad test data."""

        # Create a fake approval request (the kind we DON'T want)
        from framework.models.approval_models import ApprovalRequest, RiskLevel
        from datetime import datetime

        fake_request = ApprovalRequest(
            id="test-approval-123",  # ❌ Fake hardcoded ID
            tool_id="fake-tool",     # ❌ Fake hardcoded ID
            tool_name="fake_tool",
            arguments={},             # ❌ Empty arguments
            risk_level=RiskLevel.LOW,
            timestamp=datetime.utcnow() - timedelta(hours=2)  # ❌ Too old
        )

        # ✅ Validator should reject fake data
        with pytest.raises(ValueError, match="fake data"):
            TestDataValidator.validate_approval_request(fake_request)

    async def test_agent_tools_actually_work(self):
        """Test that agent tools created by factory actually function."""

        agent = await RealTestDataFactory.create_real_agent_with_tools()

        # ✅ Test calculator tool works for real
        result = await agent.call_tool("test_calculator", {
            "a": 5,
            "b": 3,
            "operation": "add"
        })

        # Should get real calculation result
        assert result == 8, f"Calculator should return 8, got {result}"

        # ✅ Test with multiplication
        result = await agent.call_tool("test_calculator", {
            "a": 4,
            "b": 7,
            "operation": "multiply"
        })

        assert result == 28, f"Calculator should return 28, got {result}"

        # ✅ Test file reader with real file
        test_files = await RealTestDataFactory.create_test_files(count=1)
        test_file = test_files[0]

        try:
            result = await agent.call_tool("test_file_reader", {
                "file_path": test_file
            })

            # Should read actual file content
            assert isinstance(result, str)
            assert "Test file" in result
            assert "content" in result.lower()

        finally:
            # Cleanup
            if os.path.exists(test_file):
                os.remove(test_file)