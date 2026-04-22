"""`client.knowledge_bases.*` — tenant-wide KB CRUD and search."""

from __future__ import annotations

from typing import Any, Literal

from agentflow.models import KBChunk, KBSearchResponse, KnowledgeBase
from agentflow.resources._base import AsyncResource


class AsyncKnowledgeBasesResource(AsyncResource):
    async def list(self) -> list[KnowledgeBase]:
        data = await self._transport.get_json("/api/v1/knowledge-bases")
        return [KnowledgeBase.model_validate(item) for item in data]

    async def retrieve(self, kb: str) -> KnowledgeBase:
        data = await self._transport.get_json(f"/api/v1/knowledge-bases/{kb}")
        return KnowledgeBase.model_validate(data)

    async def update(
        self,
        kb: str,
        **fields: Any,
    ) -> KnowledgeBase:
        if not fields:
            raise ValueError("No fields supplied to update")
        data = await self._transport.put_json(f"/api/v1/knowledge-bases/{kb}", json_body=fields)
        return KnowledgeBase.model_validate(data)

    async def delete(self, kb: str) -> None:
        await self._transport.request("DELETE", f"/api/v1/knowledge-bases/{kb}")

    async def search(
        self,
        kb: str,
        *,
        query: str,
        limit: int | None = None,
        search_type: Literal["semantic", "keyword", "hybrid"] | None = None,
        similarity_threshold: float | None = None,
        metadata_filters: dict[str, Any] | None = None,
        rerank: bool | None = None,
        **extra: Any,
    ) -> KBSearchResponse:
        payload: dict[str, Any] = {"query": query}
        if limit is not None:
            payload["limit"] = limit
        if search_type is not None:
            payload["search_type"] = search_type
        if similarity_threshold is not None:
            payload["similarity_threshold"] = similarity_threshold
        if metadata_filters is not None:
            payload["metadata_filters"] = metadata_filters
        if rerank is not None:
            payload["rerank"] = rerank
        payload.update(extra)
        data = await self._transport.post_json(
            f"/api/v1/knowledge-bases/{kb}/search",
            json_body=payload,
        )
        return KBSearchResponse.model_validate(data)

    async def search_multi(
        self,
        *,
        kb_ids: list[str],
        query: str,
        limit: int | None = None,
        **extra: Any,
    ) -> KBSearchResponse:
        payload: dict[str, Any] = {"kb_ids": kb_ids, "query": query}
        if limit is not None:
            payload["limit"] = limit
        payload.update(extra)
        data = await self._transport.post_json(
            "/api/v1/knowledge-bases/search",
            json_body=payload,
        )
        return KBSearchResponse.model_validate(data)

    async def refresh(self, kb: str) -> dict[str, Any]:
        return await self._transport.post_json(f"/api/v1/knowledge-bases/{kb}/refresh")

    async def list_documents(self, kb: str) -> list[dict[str, Any]]:
        data = await self._transport.get_json(f"/api/v1/knowledge-bases/{kb}/documents")
        return data["documents"]

    async def list_files(self, kb: str) -> list[dict[str, Any]]:
        return await self._transport.get_json(f"/api/v1/knowledge-bases/{kb}/files")

    async def delete_document(self, kb: str, document_id: str) -> None:
        await self._transport.request(
            "DELETE",
            f"/api/v1/knowledge-bases/{kb}/documents/{document_id}",
        )

    async def get_chunk(self, kb: str, chunk_id: str) -> KBChunk:
        data = await self._transport.get_json(f"/api/v1/knowledge-bases/{kb}/chunks/{chunk_id}")
        return KBChunk.model_validate(data)

    async def summary(self, kb: str) -> dict[str, Any]:
        return await self._transport.get_json(f"/api/v1/knowledge-bases/{kb}/summary")


__all__ = ["AsyncKnowledgeBasesResource"]
