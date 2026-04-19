"""
AgentFlow SDK Knowledge Base — create / list / search / manage KBs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import mimetypes
from pathlib import Path
from typing import Any, Literal

import httpx

from agentflow.client import Client
from framework.knowledge.constants import DEFAULT_CHUNK_SIZE
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@dataclass
class SearchResult:
    """A single search result from a knowledge base."""

    id: str
    content: str
    score: float
    source_file: str | None = None
    chunk_index: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_api_response(cls, data: dict[str, Any]) -> SearchResult:
        chunk = data.get("chunk", data)
        metadata = chunk.get("metadata", {}) if isinstance(chunk, dict) else {}
        score = data.get("score")
        if score is None and isinstance(metadata, dict):
            score = metadata.get("score", 0.0)
        return cls(
            id=chunk.get("id", ""),
            content=chunk.get("content", ""),
            score=float(score or 0.0),
            source_file=chunk.get("source_file") or chunk.get("metadata", {}).get("source_file"),
            chunk_index=chunk.get("chunk_index", 0),
            metadata=chunk.get("metadata", {}),
        )


@dataclass
class KnowledgeBase:
    """SDK handle for a knowledge base.

    Example:
        kb = await KnowledgeBase.create(
            name="Company Docs",
            description="Internal company documentation",
            files=["doc1.pdf", "doc2.pdf"],
        )
        kb = await KnowledgeBase.get("Company Docs")
        results = await kb.search("How do I submit expenses?")
        await kb.delete()
    """

    id: str
    name: str
    description: str | None = None
    tags: list[str] = field(default_factory=list)
    group: str = "Knowledge Bases"
    icon: str = "circle-stack"
    icon_color: str = "blue"

    # Chunking
    chunk_size: int = DEFAULT_CHUNK_SIZE
    overlap_percentage: float = 0.15
    chunking_strategy: str | None = None

    # Vector DB
    vector_db_type: str = "pgvector"

    # Stats
    file_count: int = 0
    chunk_count: int = 0
    document_count: int = 0

    # Multi-tenancy
    tenant_id: str | None = None
    is_public: bool = True
    created_by_user_id: str | None = None

    # Timestamps
    created_at: str | None = None
    updated_at: str | None = None

    # Agent usage
    agents_using: list[str] = field(default_factory=list)

    # Raw configuration (full server payload, for round-tripping unknown keys)
    configuration: dict[str, Any] = field(default_factory=dict)

    _client: Client | None = field(default=None, repr=False, compare=False)

    @classmethod
    def _from_api(cls, data: dict[str, Any], client: Client) -> KnowledgeBase:
        return cls(
            id=data.get("id", ""),
            name=data.get("name", ""),
            description=data.get("description"),
            tags=data.get("tags") or [],
            group=data.get("group", "Knowledge Bases"),
            icon=data.get("icon", "circle-stack"),
            icon_color=data.get("icon_color", "blue"),
            chunk_size=data.get("chunk_size", DEFAULT_CHUNK_SIZE),
            overlap_percentage=data.get("overlap_percentage", 0.15),
            chunking_strategy=data.get("chunking_strategy"),
            vector_db_type=data.get("vector_db_type", "pgvector"),
            file_count=data.get("file_count", 0),
            chunk_count=data.get("chunk_count", 0),
            document_count=data.get("document_count", 0),
            tenant_id=data.get("tenant_id"),
            is_public=data.get("is_public", True),
            created_by_user_id=data.get("created_by_user_id"),
            created_at=data.get("created_at"),
            updated_at=data.get("updated_at"),
            agents_using=data.get("agents_using") or [],
            configuration=data,
            _client=client,
        )

    @property
    def client(self) -> Client:
        return self._client or Client.get_instance()

    @classmethod
    async def create(
        cls,
        name: str,
        description: str = "",
        files: list[str] | None = None,
        url: str | None = None,
        tags: list[str] | None = None,
        group: str = "Knowledge Bases",
        icon: str | None = None,
        icon_color: str | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        overlap_percentage: float = 0.15,
        chunking_strategy: str | None = None,
        vector_db_type: str = "pgvector",
        client: Client | None = None,
    ) -> KnowledgeBase:
        """Create a new knowledge base from files OR a URL."""
        client = client or Client.get_instance()

        if url:
            payload: dict[str, Any] = {
                "name": name,
                "description": description,
                "url": url,
                "tags": ",".join(tags) if tags else "",
                "group": group,
                "chunk_size": chunk_size,
                "overlap_percentage": overlap_percentage,
                "vector_db_type": vector_db_type,
            }
            if icon:
                payload["icon"] = icon
            if icon_color:
                payload["icon_color"] = icon_color
            if chunking_strategy:
                payload["chunking_strategy"] = chunking_strategy
            response = await client.post("/knowledge-bases/create-from-url", payload)
        else:
            if not files:
                raise ValueError("KnowledgeBase.create() requires either url= or a non-empty files= list.")
            multipart_files: list[tuple[str, tuple[str, bytes, str]]] = []
            for path_str in files:
                path = Path(path_str)
                if not path.is_file():
                    raise FileNotFoundError(f"KB file not found: {path}")
                content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                multipart_files.append(("files", (path.name, path.read_bytes(), content_type)))

            form_data: dict[str, Any] = {
                "name": name,
                "description": description,
                "tags": ",".join(tags) if tags else "",
                "group": group,
                "chunk_size": str(chunk_size),
                "overlap_percentage": str(overlap_percentage),
                "vector_db_type": vector_db_type,
            }
            if icon:
                form_data["icon"] = icon
            if icon_color:
                form_data["icon_color"] = icon_color
            if chunking_strategy:
                form_data["chunking_strategy"] = chunking_strategy

            response = await client.post_multipart("/knowledge-bases", files=multipart_files, data=form_data)

        kb = cls._from_api(response.get("configuration", response), client)
        kb.id = response.get("id", kb.id)
        return kb

    @classmethod
    async def create_from_url(
        cls,
        name: str,
        url: str,
        description: str = "",
        tags: list[str] | None = None,
        group: str = "Knowledge Bases",
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        overlap_percentage: float = 0.15,
        client: Client | None = None,
    ) -> KnowledgeBase:
        """Convenience wrapper: create a knowledge base from a URL."""
        return await cls.create(
            name=name,
            url=url,
            description=description,
            tags=tags,
            group=group,
            chunk_size=chunk_size,
            overlap_percentage=overlap_percentage,
            client=client,
        )

    @classmethod
    async def get(cls, kb_id_or_name: str, client: Client | None = None) -> KnowledgeBase:
        """Get an existing knowledge base by ID or name."""
        client = client or Client.get_instance()
        try:
            response = await client.get(f"/knowledge-bases/{kb_id_or_name}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
        else:
            return cls._from_api(response, client)

        # Name search via the list endpoint.
        for kb_data in await client.get("/knowledge-bases"):
            if kb_data.get("name") == kb_id_or_name:
                return cls._from_api(kb_data, client)

        raise ValueError(f"Knowledge base not found: {kb_id_or_name}")

    @classmethod
    async def list(cls, client: Client | None = None) -> list[KnowledgeBase]:
        """List all knowledge bases."""
        client = client or Client.get_instance()
        kbs = await client.get("/knowledge-bases")
        return [cls._from_api(kb, client) for kb in kbs]

    @classmethod
    async def list_for_agent(cls, agent_id: str, client: Client | None = None) -> list[KnowledgeBase]:
        """List knowledge bases assigned to a specific agent."""
        client = client or Client.get_instance()
        kbs = await client.get(f"/agents/{agent_id}/knowledge-bases")
        return [cls._from_api(kb, client) for kb in kbs]

    async def attach_to_agent(self, agent_id: str) -> None:
        """Attach this KB to an agent via the ``agent_knowledge_bases`` junction."""
        await self.client.post(f"/agents/{agent_id}/knowledge-bases/{self.id}", {})

    async def detach_from_agent(self, agent_id: str) -> None:
        """Detach this KB from an agent."""
        await self.client.delete(f"/agents/{agent_id}/knowledge-bases/{self.id}")

    async def search(
        self,
        query: str,
        limit: int = 10,
        search_type: Literal["semantic", "keyword", "hybrid"] = "hybrid",
        similarity_threshold: float = 0.1,
        enable_query_rewrite: bool = False,
        enable_query_expansion: bool = False,
        enable_hyde: bool = False,
        enable_mmr: bool = True,
        mmr_lambda: float = 0.5,
        alpha: float | None = None,
        metadata_filters: dict[str, Any] | None = None,
        rerank: bool | None = None,
        **kwargs,
    ) -> list[SearchResult]:
        """Search the knowledge base."""
        payload: dict[str, Any] = {
            "query": query,
            "limit": limit,
            "search_type": search_type,
            "similarity_threshold": similarity_threshold,
            "enable_query_rewrite": enable_query_rewrite,
            "enable_query_expansion": enable_query_expansion,
            "enable_hyde": enable_hyde,
            "enable_mmr": enable_mmr,
            "mmr_lambda": mmr_lambda,
        }
        if alpha is not None:
            payload["alpha"] = alpha
        if metadata_filters is not None:
            payload["metadata_filters"] = metadata_filters
        if rerank is not None:
            payload["rerank"] = rerank
        payload.update(kwargs)

        response = await self.client.post(f"/knowledge-bases/{self.id}/search", payload)
        return [SearchResult.from_api_response(d) for d in response.get("documents", [])]

    async def update(
        self,
        description: str | None = None,
        tags: list[str] | None = None,
        group: str | None = None,
        icon: str | None = None,
        icon_color: str | None = None,
        chunk_size: int | None = None,
        overlap_percentage: float | None = None,
    ) -> KnowledgeBase:
        """Partial update — any field left as ``None`` stays unchanged."""
        payload: dict[str, Any] = {}
        if description is not None:
            payload["description"] = description
        if tags is not None:
            payload["tags"] = tags
        if group is not None:
            payload["group"] = group
        if icon is not None:
            payload["icon"] = icon
        if icon_color is not None:
            payload["icon_color"] = icon_color
        if chunk_size is not None:
            payload["chunk_size"] = chunk_size
        if overlap_percentage is not None:
            payload["overlap_percentage"] = overlap_percentage

        if not payload:
            return self

        await self.client.put(f"/knowledge-bases/{self.id}", payload)
        for k, v in payload.items():
            setattr(self, k, v)
        return self

    async def refresh(self) -> dict[str, Any]:
        """Re-process all documents and update embeddings."""
        return await self.client.post(f"/knowledge-bases/{self.id}/refresh", {})

    async def get_files(self) -> list[dict[str, Any]]:
        """Get list of files in the knowledge base."""
        response = await self.client.get(f"/knowledge-bases/{self.id}/files")
        return response.get("files", response) if isinstance(response, dict) else response

    async def get_documents(self) -> list[dict[str, Any]]:
        """Get list of documents in the knowledge base."""
        response = await self.client.get(f"/knowledge-bases/{self.id}/documents")
        return response.get("documents", response) if isinstance(response, dict) else response

    async def get_summary(self) -> dict[str, Any]:
        """Get a summary of the knowledge base."""
        return await self.client.get(f"/knowledge-bases/{self.id}/summary")

    async def get_stats(self) -> dict[str, Any]:
        """Get detailed statistics for the knowledge base."""
        response = await self.client.get(f"/knowledge-bases/{self.id}")
        return {
            "file_count": response.get("file_count", 0),
            "chunk_count": response.get("chunk_count", 0),
            "document_count": response.get("document_count", 0),
            "created_at": response.get("created_at"),
            "updated_at": response.get("updated_at"),
            "agents_using": response.get("agents_using", []),
        }

    async def delete(self) -> bool:
        """Delete the knowledge base."""
        await self.client.delete(f"/knowledge-bases/{self.id}")
        return True

    async def delete_document(self, document_id: str) -> bool:
        """Delete a specific document from the knowledge base."""
        await self.client.delete(f"/knowledge-bases/{self.id}/documents/{document_id}")
        return True
