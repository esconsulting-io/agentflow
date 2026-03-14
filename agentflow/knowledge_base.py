"""
AgentFlow SDK Knowledge Base

Provides a simple interface for creating, managing, and searching knowledge bases.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from agentflow.client import Client
from framework.knowledge.constants import DEFAULT_CHUNK_SIZE
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


@dataclass
class KBConfig:
    """Knowledge base configuration data."""
    
    id: str
    name: str
    description: str | None = None
    tags: list[str] = field(default_factory=list)
    group: str = "Knowledge Bases"
    icon: str = "circle-stack"
    icon_color: str = "blue"
    
    # Chunking configuration
    chunk_size: int = DEFAULT_CHUNK_SIZE
    overlap_percentage: float = 0.15
    chunking_strategy: str | None = None
    
    # Vector DB configuration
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
    
    # Raw configuration
    configuration: dict[str, Any] = field(default_factory=dict)
    
    @classmethod
    def from_api_response(cls, data: dict[str, Any]) -> "KBConfig":
        """Create KBConfig from API response."""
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
        )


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
    def from_api_response(cls, data: dict[str, Any]) -> "SearchResult":
        """Create SearchResult from API response."""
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


class KnowledgeBase:
    """
    SDK interface for AgentFlow knowledge bases.
    
    Provides class methods for creating and retrieving knowledge bases,
    and instance methods for searching and managing them.
    
    Example:
        # Create a new knowledge base from files
        kb = await KnowledgeBase.create(
            name="Company Docs",
            description="Internal company documentation",
            files=["doc1.pdf", "doc2.pdf"],
        )
        
        # Get an existing knowledge base
        kb = await KnowledgeBase.get("Company Docs")
        
        # Search the knowledge base
        results = await kb.search("How do I submit expenses?")
        
        # Delete the knowledge base
        await kb.delete()
    """
    
    def __init__(self, config: KBConfig, client: Client | None = None):
        """
        Initialize a KnowledgeBase instance.
        
        Args:
            config: Knowledge base configuration
            client: HTTP client (uses global client if not provided)
        """
        self.config = config
        self._client = client or Client.get_instance()
    
    @property
    def id(self) -> str:
        """Knowledge base ID."""
        return self.config.id
    
    @property
    def name(self) -> str:
        """Knowledge base name."""
        return self.config.name
    
    @property
    def description(self) -> str | None:
        """Knowledge base description."""
        return self.config.description
    
    @property
    def tags(self) -> list[str]:
        """Knowledge base tags."""
        return self.config.tags
    
    @property
    def file_count(self) -> int:
        """Number of files in the knowledge base."""
        return self.config.file_count
    
    @property
    def chunk_count(self) -> int:
        """Number of chunks in the knowledge base."""
        return self.config.chunk_count
    
    # === Class Methods for KB Management ===
    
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
    ) -> "KnowledgeBase":
        """
        Create a new knowledge base.
        
        Can create from files or from a URL.
        
        Args:
            name: Knowledge base name
            description: Description of the knowledge base
            files: List of file paths to include (for file-based KB)
            url: URL to crawl (for URL-based KB)
            tags: Tags for categorization
            group: Group for organization
            icon: Icon identifier
            icon_color: Icon color
            chunk_size: Size of text chunks
            overlap_percentage: Overlap between chunks (0.0-1.0)
            chunking_strategy: Chunking strategy to use
            vector_db_type: Vector database type (pgvector, faiss, chroma)
            client: HTTP client (uses global client if not provided)
            
        Returns:
            Created KnowledgeBase instance
            
        Example:
            # Create from files
            kb = await KnowledgeBase.create(
                name="Company Docs",
                files=["doc1.pdf", "doc2.pdf"],
            )
            
            # Create from URL
            kb = await KnowledgeBase.create(
                name="Website Content",
                url="https://example.com/docs",
            )
        """
        client = client or Client.get_instance()
        
        if url:
            # Create from URL
            payload = {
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
            # Create from files
            # Note: File upload requires multipart form data
            # For now, we'll use the JSON endpoint with file paths
            # In production, you'd use actual file uploads
            
            # This is a simplified version - actual file upload would need
            # multipart/form-data handling
            raise NotImplementedError(
                "File upload via SDK not yet implemented. "
                "Use the REST API directly with multipart/form-data, "
                "or use url parameter for URL-based knowledge bases."
            )
        
        config = KBConfig.from_api_response(response.get("configuration", response))
        config.id = response.get("id", config.id)
        
        logger.info(f"Created knowledge base '{name}' (ID: {config.id})")
        return cls(config, client)
    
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
    ) -> "KnowledgeBase":
        """
        Create a knowledge base from a URL.
        
        Args:
            name: Knowledge base name
            url: URL to crawl and index
            description: Description of the knowledge base
            tags: Tags for categorization
            group: Group for organization
            chunk_size: Size of text chunks
            overlap_percentage: Overlap between chunks
            client: HTTP client
            
        Returns:
            Created KnowledgeBase instance
        """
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
    async def get(
        cls,
        kb_id_or_name: str,
        client: Client | None = None,
    ) -> "KnowledgeBase":
        """
        Get an existing knowledge base by ID or name.
        
        Args:
            kb_id_or_name: Knowledge base ID or name
            client: HTTP client (uses global client if not provided)
            
        Returns:
            KnowledgeBase instance
        """
        client = client or Client.get_instance()
        
        # Try to get by ID first
        try:
            response = await client.get(f"/knowledge-bases/{kb_id_or_name}")
            config = KBConfig.from_api_response(response)
            return cls(config, client)
        except Exception:
            pass
        
        # Try to find by name in KB list
        kbs = await client.get("/knowledge-bases")
        
        for kb_data in kbs:
            if kb_data.get("name") == kb_id_or_name:
                config = KBConfig.from_api_response(kb_data)
                return cls(config, client)
        
        raise ValueError(f"Knowledge base not found: {kb_id_or_name}")
    
    @classmethod
    async def list(
        cls,
        client: Client | None = None,
    ) -> list["KnowledgeBase"]:
        """
        List all knowledge bases.
        
        Args:
            client: HTTP client (uses global client if not provided)
            
        Returns:
            List of KnowledgeBase instances
        """
        client = client or Client.get_instance()
        
        response = await client.get("/knowledge-bases")
        
        # Response is a list directly
        kbs = response if isinstance(response, list) else response.get("knowledge_bases", [])
        
        return [cls(KBConfig.from_api_response(kb), client) for kb in kbs]
    
    # === Instance Methods ===
    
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
        """
        Search the knowledge base.
        
        Args:
            query: Search query string
            limit: Maximum number of results (1-100)
            search_type: Type of search (semantic, keyword, hybrid)
            similarity_threshold: Minimum similarity score (0.0-1.0)
            enable_query_rewrite: Enable LLM-powered query rewriting
            enable_query_expansion: Expand query with related terms
            enable_hyde: Use HyDE technique
            enable_mmr: Enable Maximal Marginal Relevance for diversity
            mmr_lambda: MMR balance (1.0=relevance, 0.0=diversity)
            alpha: Hybrid search weight (0=keyword, 1=semantic)
            metadata_filters: Filters for document metadata
            rerank: Enable result reranking
            **kwargs: Additional search parameters
            
        Returns:
            List of SearchResult objects
            
        Example:
            results = await kb.search(
                "How do I submit expenses?",
                limit=5,
                search_type="hybrid",
            )
            
            for result in results:
                print(f"Score: {result.score:.2f}")
                print(f"Content: {result.content[:200]}...")
        """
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
        
        # Add any additional kwargs
        payload.update(kwargs)
        
        response = await self._client.post(f"/knowledge-bases/{self.id}/search", payload)
        
        documents = response.get("documents", [])
        return [SearchResult.from_api_response(d) for d in documents]
    
    async def update(
        self,
        description: str | None = None,
        tags: list[str] | None = None,
        group: str | None = None,
        icon: str | None = None,
        icon_color: str | None = None,
        chunk_size: int | None = None,
        overlap_percentage: float | None = None,
    ) -> "KnowledgeBase":
        """
        Update the knowledge base configuration.
        
        Args:
            description: New description
            tags: New tags
            group: New group
            icon: New icon
            icon_color: New icon color
            chunk_size: New chunk size
            overlap_percentage: New overlap percentage
            
        Returns:
            Updated KnowledgeBase instance (self)
        """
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
            logger.warning("No fields provided for update")
            return self
        
        response = await self._client.put(f"/knowledge-bases/{self.id}", payload)
        
        # Update local config
        if description is not None:
            self.config.description = description
        if tags is not None:
            self.config.tags = tags
        if group is not None:
            self.config.group = group
        if icon is not None:
            self.config.icon = icon
        if icon_color is not None:
            self.config.icon_color = icon_color
        if chunk_size is not None:
            self.config.chunk_size = chunk_size
        if overlap_percentage is not None:
            self.config.overlap_percentage = overlap_percentage
        
        logger.info(f"Updated knowledge base '{self.name}' (ID: {self.id})")
        return self
    
    async def refresh(self) -> dict[str, Any]:
        """
        Refresh/re-index the knowledge base.
        
        Re-processes all documents and updates embeddings.
        
        Returns:
            Refresh status information
        """
        response = await self._client.post(f"/knowledge-bases/{self.id}/refresh", {})
        logger.info(f"Refreshed knowledge base '{self.name}'")
        return response
    
    async def get_files(self) -> list[dict[str, Any]]:
        """
        Get list of files in the knowledge base.
        
        Returns:
            List of file information dictionaries
        """
        response = await self._client.get(f"/knowledge-bases/{self.id}/files")
        return response.get("files", response) if isinstance(response, dict) else response
    
    async def get_documents(self) -> list[dict[str, Any]]:
        """
        Get list of documents in the knowledge base.
        
        Returns:
            List of document information dictionaries
        """
        response = await self._client.get(f"/knowledge-bases/{self.id}/documents")
        return response.get("documents", response) if isinstance(response, dict) else response
    
    async def get_summary(self) -> dict[str, Any]:
        """
        Get a summary of the knowledge base.
        
        Returns:
            Summary information including stats and metadata
        """
        return await self._client.get(f"/knowledge-bases/{self.id}/summary")
    
    async def get_stats(self) -> dict[str, Any]:
        """
        Get detailed statistics for the knowledge base.
        
        Returns:
            Statistics including file count, chunk count, etc.
        """
        # Get full KB info which includes stats
        response = await self._client.get(f"/knowledge-bases/{self.id}")
        return {
            "file_count": response.get("file_count", 0),
            "chunk_count": response.get("chunk_count", 0),
            "document_count": response.get("document_count", 0),
            "created_at": response.get("created_at"),
            "updated_at": response.get("updated_at"),
            "agents_using": response.get("agents_using", []),
        }
    
    async def delete(self) -> bool:
        """
        Delete the knowledge base.
        
        Returns:
            True if deleted successfully
        """
        await self._client.delete(f"/knowledge-bases/{self.id}")
        logger.info(f"Deleted knowledge base '{self.name}' (ID: {self.id})")
        return True
    
    async def delete_document(self, document_id: str) -> bool:
        """
        Delete a specific document from the knowledge base.
        
        Args:
            document_id: ID of the document to delete
            
        Returns:
            True if deleted successfully
        """
        await self._client.delete(f"/knowledge-bases/{self.id}/documents/{document_id}")
        logger.info(f"Deleted document '{document_id}' from KB '{self.name}'")
        return True
    
    def __repr__(self) -> str:
        return f"KnowledgeBase(id='{self.id}', name='{self.name}')"
    
    def __str__(self) -> str:
        return f"KnowledgeBase: {self.name} ({self.id})"


# Alias for shorter name
KB = KnowledgeBase

