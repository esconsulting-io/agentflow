"""
AgentFlow SDK Approval

Tool execution approval management.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agentflow.client import Client
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@dataclass
class ApprovalInfo:
    """Approval request metadata."""

    id: str
    tool_name: str
    tool_id: str
    agent_id: str
    status: str
    arguments: dict[str, Any] = field(default_factory=dict)
    created_at: str | None = None
    expires_at: str | None = None
    conversation_id: str | None = None

    @classmethod
    def from_api_response(cls, data: dict[str, Any]) -> ApprovalInfo:
        return cls(
            id=data.get("id") or data.get("approval_id", ""),
            tool_name=data.get("tool_name", ""),
            tool_id=data.get("tool_id", ""),
            agent_id=data.get("agent_id", ""),
            status=data.get("status", ""),
            arguments=data.get("arguments") or {},
            created_at=data.get("created_at"),
            expires_at=data.get("expires_at"),
            conversation_id=data.get("conversation_id"),
        )


class Approval:
    """
    SDK interface for tool execution approvals.

    Approvals gate tool executions that require human review before proceeding.

    Example:
        import agentflow as af

        af.Client(endpoint="http://localhost:8000")

        # List pending approvals
        pending = await af.Approval.list_pending()

        # Approve or deny
        await pending[0].approve(reason="Looks good")
        await pending[1].deny(reason="Too risky")

        # Get dashboard summary
        summary = await af.Approval.get_summary()
    """

    def __init__(self, info: ApprovalInfo, client: Client | None = None):
        self.info = info
        self._client = client or Client.get_instance()

    @property
    def id(self) -> str:
        return self.info.id

    @property
    def tool_name(self) -> str:
        return self.info.tool_name

    @property
    def tool_id(self) -> str:
        return self.info.tool_id

    @property
    def agent_id(self) -> str:
        return self.info.agent_id

    @property
    def status(self) -> str:
        return self.info.status

    @property
    def arguments(self) -> dict[str, Any]:
        return self.info.arguments

    # === Class Methods ===

    @classmethod
    async def list_pending(cls, client: Client | None = None) -> list[Approval]:
        """
        List all pending approval requests.

        Args:
            client: HTTP client (uses global client if not provided)

        Returns:
            List of pending Approval instances
        """
        client = client or Client.get_instance()
        response = await client.get("/api/approvals/pending")
        approvals = response if isinstance(response, list) else response.get("approvals", [])
        return [cls(ApprovalInfo.from_api_response(a), client) for a in approvals]

    @classmethod
    async def get(
        cls,
        approval_id: str,
        client: Client | None = None,
    ) -> Approval:
        """
        Get an approval request by ID.

        Args:
            approval_id: Approval ID
            client: HTTP client (uses global client if not provided)

        Returns:
            Approval instance
        """
        client = client or Client.get_instance()
        response = await client.get(f"/api/approvals/{approval_id}")
        return cls(ApprovalInfo.from_api_response(response), client)

    @classmethod
    async def get_stats(
        cls,
        tool_id: str,
        client: Client | None = None,
    ) -> dict[str, Any]:
        """
        Get approval statistics for a specific tool.

        Args:
            tool_id: Tool ID
            client: HTTP client (uses global client if not provided)

        Returns:
            Stats dict
        """
        client = client or Client.get_instance()
        return await client.get(f"/api/approvals/tools/{tool_id}/stats")

    @classmethod
    async def get_summary(cls, client: Client | None = None) -> dict[str, Any]:
        """
        Get the approvals dashboard summary.

        Args:
            client: HTTP client (uses global client if not provided)

        Returns:
            Dashboard summary dict
        """
        client = client or Client.get_instance()
        return await client.get("/api/approvals/dashboard/summary")

    @classmethod
    async def bulk_respond(
        cls,
        responses: list[dict[str, Any]],
        client: Client | None = None,
    ) -> dict[str, Any]:
        """
        Respond to multiple approval requests at once.

        Args:
            responses: List of response dicts, each with id, status, and optional reason
            client: HTTP client (uses global client if not provided)

        Returns:
            API response
        """
        client = client or Client.get_instance()
        return await client.post("/api/approvals/bulk-respond", {"responses": responses})

    # === Instance Methods ===

    async def approve(self, reason: str | None = None) -> Approval:
        """
        Approve this request.

        Args:
            reason: Optional reason for approval

        Returns:
            Updated Approval (self)
        """
        payload: dict[str, Any] = {"status": "approved"}
        if reason:
            payload["reason"] = reason
        await self._client.post(f"/api/approvals/{self.id}/respond", payload)
        self.info.status = "approved"
        logger.info(f"Approved approval '{self.id}'")
        return self

    async def deny(self, reason: str | None = None) -> Approval:
        """
        Deny this request.

        Args:
            reason: Optional reason for denial

        Returns:
            Updated Approval (self)
        """
        payload: dict[str, Any] = {"status": "denied"}
        if reason:
            payload["reason"] = reason
        await self._client.post(f"/api/approvals/{self.id}/respond", payload)
        self.info.status = "denied"
        logger.info(f"Denied approval '{self.id}'")
        return self

    async def cancel(self) -> bool:
        """
        Cancel this approval request.

        Returns:
            True if cancelled
        """
        await self._client.delete(f"/api/approvals/{self.id}")
        self.info.status = "cancelled"
        logger.info(f"Cancelled approval '{self.id}'")
        return True

    def __repr__(self) -> str:
        return f"Approval(id='{self.id}', tool='{self.tool_name}', status='{self.status}')"

    def __str__(self) -> str:
        return f"Approval: {self.tool_name} ({self.status})"
