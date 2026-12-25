#!/usr/bin/env python3
"""Factories for test identifiers and real approval requests."""

import time
import uuid

from agentflow_core.models.approval_models import ApprovalRequest
from agentflow_core.observability.enhanced_logger import get_logger
from tests.fixtures.principals import canonical_test_user_id

logger = get_logger()


class RealTestDataFactory:
    """Create unique identifiers and real approval requests for tests."""

    @staticmethod
    def create_unique_id(prefix: str = "test") -> str:
        """Create a unique ID for test data to avoid collisions."""
        return f"{prefix}_{int(time.time())}_{uuid.uuid4().hex[:8]}"

    @staticmethod
    def create_uuid() -> str:
        """Create a canonical UUID string for APIs that require one."""
        return str(uuid.uuid4())

    @staticmethod
    async def create_real_approval_request(
        tool_name: str = "test_restricted_tool", agent_name: str | None = None
    ) -> ApprovalRequest:
        """Create an approval request that can be processed by the approval system."""
        if not agent_name:
            agent_name = RealTestDataFactory.create_unique_id("TestAgent")

        request = ApprovalRequest(
            tool_id=RealTestDataFactory.create_unique_id("tool"),
            tool_name=tool_name,
            arguments={"test_param": "test_value", "file_path": "/tmp/test_file.txt"},
            description=f"Test approval request for {tool_name}",
            conversation_id=RealTestDataFactory.create_unique_id("conv"),
            user_id=canonical_test_user_id(RealTestDataFactory.create_unique_id("approval-user")),
            agent_name=agent_name,
            call_id=RealTestDataFactory.create_unique_id("call"),
        )

        logger.info(f"Created real approval request {request.id} for tool '{tool_name}'")
        return request


__all__ = ["RealTestDataFactory"]
