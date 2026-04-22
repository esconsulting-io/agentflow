"""`client.approvals.*` — pending approval queue and responses."""

from __future__ import annotations

from typing import Any, Literal

from agentflow.models import ApprovalListPage, ApprovalRequest
from agentflow.resources._base import AsyncResource

ApprovalDecision = Literal["approved", "denied"]


class AsyncApprovalsResource(AsyncResource):
    async def list(
        self,
        *,
        page: int = 1,
        page_size: int = 20,
        tool_name: str | None = None,
        include_expired: bool = False,
    ) -> ApprovalListPage:
        params: dict[str, Any] = {
            "page": page,
            "page_size": page_size,
            "include_expired": include_expired,
        }
        if tool_name is not None:
            params["tool_name"] = tool_name
        data = await self._transport.get_json("/api/v1/approvals/pending", params=params)
        return ApprovalListPage.model_validate(data)

    async def retrieve(self, approval_id: str) -> ApprovalRequest:
        data = await self._transport.get_json(f"/api/v1/approvals/{approval_id}")
        return ApprovalRequest.model_validate(data)

    async def respond(
        self,
        approval_id: str,
        *,
        decision: ApprovalDecision,
        reason: str | None = None,
        modified_arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"status": decision}
        if reason is not None:
            body["reason"] = reason
        if modified_arguments is not None:
            body["modified_arguments"] = modified_arguments
        return await self._transport.post_json(
            f"/api/v1/approvals/{approval_id}/respond",
            json_body=body,
        )

    async def bulk_respond(
        self,
        *,
        approval_ids: list[str],
        decision: ApprovalDecision,
        reason: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"approval_ids": approval_ids, "status": decision}
        if reason is not None:
            body["reason"] = reason
        return await self._transport.post_json(
            "/api/v1/approvals/bulk-respond",
            json_body=body,
        )

    async def cancel(self, approval_id: str, *, reason: str | None = None) -> dict[str, Any]:
        params = {"reason": reason} if reason is not None else None
        response = await self._transport.request(
            "DELETE",
            f"/api/v1/approvals/{approval_id}",
            params=params,
        )
        return response.json()

    async def summary(self) -> dict[str, Any]:
        return await self._transport.get_json("/api/v1/approvals/dashboard/summary")

    async def tool_stats(self, tool_id: str) -> dict[str, Any]:
        return await self._transport.get_json(f"/api/v1/approvals/tools/{tool_id}/stats")


__all__ = ["ApprovalDecision", "AsyncApprovalsResource"]
