from __future__ import annotations
import os
import hashlib
from typing import List, Dict, AsyncGenerator, Optional
from framework.models import StreamChunk, ChunkType, MessageRole, KnowledgeConfig
from .base import BaseKnowledgeSource, BaseEmbedder, BaseVectorDB, Document
from .rerankers.sentence_transformer import SentenceTransformerReranker
from .query_rewriters.llm_rewriter import LLMQueryRewriter
from ..services import ServiceRegistry
from ..llm_service import LLMService

# Import all source types
from .sources.file import FileKnowledgeSource
from .sources.pdf import PdfKnowledgeSource
from .sources.url import UrlKnowledgeSource
from .sources.docx import DocxKnowledgeSource

# Import VDB types
from .vectordb.faiss_db import FaissVectorDB
from .vectordb.chroma_db import ChromaVectorDB

# Import Embedder types
from .embedders.sentence_transformer import SentenceTransformerEmbedder

class KnowledgeManager:
    """
    Manages a single knowledge base, including loading, embedding, caching, and searching.
    """
    def __init__(
        self,
        config: KnowledgeConfig,
    ):
        self.config = config
        
        # Source Factory
        self.source = self._create_source()

        # For now, embedder and vector_db are hardcoded, but could also be factories
        self.embedder = SentenceTransformerEmbedder()
        self.vector_db = self._create_vector_db()

        self.reranker = (
            SentenceTransformerReranker(model_name=config.reranker_config.model_name)
            if config.reranker_config
            else None
        )
        self.query_rewriter = (
            LLMQueryRewriter(llm_service=ServiceRegistry.get('llm_service', LLMService))
            if config.query_rewriter_config and config.query_rewriter_config.enabled
            else None
        )
        self.cache_dir = os.path.join("agent-server", ".cache", "knowledge")
        self.cache_path = os.path.join(self.cache_dir, self._get_config_hash())

    def _create_vector_db(self) -> BaseVectorDB:
        """Factory method to create the appropriate vector DB."""
        if self.config.vector_db_type == "faiss":
            return FaissVectorDB()
        elif self.config.vector_db_type == "chroma":
            collection_name = self.config.collection_name or self.config.name
            path = os.path.join("agent-server", ".chroma", self.config.name)
            return ChromaVectorDB(path=path, collection_name=collection_name, embedder=self.embedder)
        else:
            raise ValueError(f"Unsupported vector DB type: {self.config.vector_db_type}")

    def _create_source(self) -> BaseKnowledgeSource:
        """Factory method to create the appropriate knowledge source."""
        source_type = self.config.source_type
        paths = self.config.source_paths or []
        
        if source_type == "file":
            return FileKnowledgeSource(paths, self.config.chunk_size, self.config.chunk_overlap)
        elif source_type == "pdf":
            return PdfKnowledgeSource(paths, self.config.chunk_size, self.config.chunk_overlap)
        elif source_type == "docx":
            return DocxKnowledgeSource(paths, self.config.chunk_size, self.config.chunk_overlap)
        elif source_type == "url":
            return UrlKnowledgeSource(urls=paths, chunk_size=self.config.chunk_size, chunk_overlap=self.config.chunk_overlap)
        else:
            raise ValueError(f"Unsupported knowledge source type: {source_type}")

    def _get_config_hash(self) -> str:
        """Creates a hash of the config to use as a cache key."""
        # A stable hash is important for caching
        source_paths = sorted(self.config.source_paths or [])
        hash_content = (
            f"{self.config.name}:{self.config.source_type}:{','.join(source_paths)}:"
            f"{self.config.chunk_size}:{self.config.chunk_overlap}"
        )
        if self.config.vector_db_type == "chroma":
            hash_content += f":vdb_chroma"
        if self.config.reranker_config:
            hash_content += f":rerank_{self.config.reranker_config.model_name}_{self.config.reranker_config.top_n}"
        if self.config.query_rewriter_config:
            hash_content += f":rewrite_{self.config.query_rewriter_config.model_name}"
        return hashlib.md5(hash_content.encode()).hexdigest()

    def _is_cache_valid(self) -> bool:
        """Checks if the cached index is up-to-date."""
        if not self.vector_db.index_exists(self.cache_path):
            return False

        # Check if any source file is newer than the cache file
        try:
            cache_mod_time = os.path.getmtime(f"{self.cache_path}.faiss")
            for path in self.config.source_paths:
                if os.path.getmtime(path) > cache_mod_time:
                    return False
        except FileNotFoundError:
            return False

        return True

    async def build_or_load(self):
        """
        Loads the vector DB from cache if valid, otherwise builds it from source.
        """
        if self._is_cache_valid():
            print(f"Loading knowledge base '{self.config.name}' from cache.")
            await self.vector_db.load(self.cache_path)
        else:
            print(f"Building knowledge base '{self.config.name}' from source...")
            docs_to_embed: List[Document] = []
            async for doc in self.source.load():
                docs_to_embed.append(doc)

            if docs_to_embed:
                contents = [doc.content for doc in docs_to_embed]
                embeddings = await self.embedder.embed_documents(contents)
                await self.vector_db.add_documents(docs_to_embed, embeddings)
                await self.vector_db.save(self.cache_path)
                print(f"Knowledge base '{self.config.name}' built and cached successfully.")

    async def search(
        self,
        query: str,
        agent_chunk_context: Dict[str, Any],
        history: Optional[List[Dict[str, Any]]] = None
    ) -> AsyncGenerator[StreamChunk, None]:
        """
        Searches the knowledge base and yields progress chunks.
        Optionally uses conversation history for query rewriting.
        """
        yield StreamChunk(
            type=ChunkType.KNOWLEDGE_START,
            content=f"Searching knowledge base: '{self.config.name}'...",
            **agent_chunk_context
        )

        # Rewrite query if enabled
        final_query = query
        if self.query_rewriter:
            yield StreamChunk(
                type=ChunkType.KNOWLEDGE_REWRITE_QUERY,
                content=f"Rewriting query for clarity...",
                **agent_chunk_context
            )
            final_query = await self.query_rewriter.rewrite(query, history)
            yield StreamChunk(
                type=ChunkType.KNOWLEDGE_REWRITE_QUERY,
                content=f"Rewritten query: '{final_query}'",
                **agent_chunk_context
            )

        query_embedding = await self.embedder.embed_query(final_query)

        yield StreamChunk(
            type=ChunkType.KNOWLEDGE_SEARCH,
            content=f"Searching for relevant documents for query: '{final_query[:50]}...'",
            **agent_chunk_context
        )

        search_results = await self.vector_db.search(
            query_embedding=query_embedding,
            top_k=self.config.top_k,
            threshold=self.config.similarity_threshold,
            query=final_query,
            search_type=self.config.search_type,
            context_window=self.config.context_window,
        )
        
        documents = [doc for doc, score in search_results]

        if self.reranker and documents:
            yield StreamChunk(
                type=ChunkType.KNOWLEDGE_RERANK,
                content=f"Reranking {len(documents)} documents for relevance...",
                **agent_chunk_context
            )
            documents = await self.reranker.rerank(final_query, documents)
            if self.config.reranker_config:
                documents = documents[:self.config.reranker_config.top_n]

        yield StreamChunk(
            type=ChunkType.KNOWLEDGE_RESULT,
            content=f"Found {len(documents)} relevant document(s).",
            **agent_chunk_context
        )

        yield documents

        yield StreamChunk(
            type=ChunkType.KNOWLEDGE_END,
            content="Knowledge base search complete.",
            **agent_chunk_context
        ) 