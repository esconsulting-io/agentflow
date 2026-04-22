"""
AgentFlow SDK Approval — tool execution approval requests.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agentflow.client import Client


@dataclass
class Approval:
    """SDK handle for a tool execution approval request.

    Approvals gate tool executions that require human review before proceeding.

    Example:
        import agentflow as af

        af.Client(endpoint="http://localhost:8000")

        pending = await af.Approval.list_pending()
        await pending[0].approve(reason="Looks good")
        await pending[1].deny(reason="Too risky")
    """

    id: str
    tool_name: str
    tool_id: str
    agent_id: str
    status: str
    arguments: dict[str, Any] = field(default_factory=dict)
    created_at: str | None = None
    expires_at: str | None = None
    conversation_id: str | None = None
    _client: Client | None = field(default=None, repr=False, compare=False)

    @classmethod
    def _from_api(cls, data: dict[str, Any], client: Client) -> Approval:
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
            _client=client,
        )

    @property
    def client(self) -> Client:
        return self._client or Client.get_instance()

    @classmethod
    async def list_pending(cls, client: Client | None = None) -> list[Approval]:
        """List all pending approval requests."""
        client = client or Client.get_instance()
        response = await client.get("/api/v1/approvals/pending")
        rows = response if isinstance(response, list) else response.get("approvals", [])
        return [cls._from_api(a, client) for a in rows]

    @classmethod
    async def get(cls, approval_id: str, client: Client | None = None) -> Approval:
        """Get an approval request by ID."""
        client = client or Client.get_instance()
        response = await client.get(f"/api/v1/approvals/{approval_id}")
        return cls._from_api(response, client)

    @classmethod
    async def get_stats(cls, tool_id: str, client: Client | None = None) -> dict[str, Any]:
        """Get approval statistics for a specific tool."""
        client = client or Client.get_instance()
        return await client.get(f"/api/v1/approvals/tools/{tool_id}/stats")

    @classmethod
    async def get_summary(cls, client: Client | None = None) -> dict[str, Any]:
        """Get the approvals dashboard summary."""
        client = client or Client.get_instance()
        return await client.get("/api/v1/approvals/dashboard/summary")

    @classmethod
    async def bulk_respond(cls, responses: list[dict[str, Any]], client: Client | None = None) -> dict[str, Any]:
        """Respond to multiple approval requests at once."""
        client = client or Client.get_instance()
        return await client.post("/api/v1/approvals/bulk-respond", {"responses": responses})

    async def approve(self, reason: str | None = None) -> Approval:
        """Approve this request. Returns self with refreshed status."""
        payload: dict[str, Any] = {"status": "approved"}
        if reason:
            payload["reason"] = reason
        await self.client.post(f"/api/v1/approvals/{self.id}/respond", payload)
        self.status = "approved"
        return self

    async def deny(self, reason: str | None = None) -> Approval:
        """Deny this request. Returns self with refreshed status."""
        payload: dict[str, Any] = {"status": "denied"}
        if reason:
            payload["reason"] = reason
        await self.client.post(f"/api/v1/approvals/{self.id}/respond", payload)
        self.status = "denied"
        return self

    async def cancel(self) -> bool:
        """Cancel this approval request."""
        await self.client.delete(f"/api/v1/approvals/{self.id}")
        self.status = "cancelled"
        return True
