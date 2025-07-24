"""
KnowledgeBase - Universal Knowledge Base Implementation

This module provides the foundational KnowledgeBase class that provides
standardized access to any vector database implementation following the
same patterns as BaseTool and BaseAgent.

Key Features:
1. Universal Interface: Standardized search methods across all KB implementations
2. Simple Configuration: Direct kwargs instead of complex config objects
3. UI Integration: Rich metadata for frontend display and organization
4. Advanced Features: Query rewriting, reranking, multiple search types
5. Caching: Automatic caching and validation of processed documents
6. Multiple Sources: Support for files, PDFs, URLs, and more

Usage:
    # Simple usage
    kb = KnowledgeBase(
        name="my_docs",
        description="My document collection",
        source_paths=["./docs/*.pdf", "./docs/*.txt"]
    )
    
    # Advanced usage
    kb = KnowledgeBase(
        name="advanced_kb", 
        description="Advanced knowledge base",
        source_paths=["./docs/"],
        source_type="pdf",
        vector_db_type="chroma",
        enable_reranking=True,
        enable_query_rewriting=True
    )
    
    # Search with options
    results = await kb.search(
        "What is machine learning?",
        search_type="hybrid",
        top_k=10,
        enable_query_expansion=True
    )
"""

from enum import Enum
from typing import Dict, List, Optional, Any, Union, AsyncGenerator
import asyncio
import logging
import os
import hashlib
import uuid
from pathlib import Path
from datetime import datetime, timezone

# Import knowledge base components
from .base import BaseKnowledgeSource, BaseVectorDB, Document as BaseDocument
from .rerankers.sentence_transformer import SentenceTransformerReranker
from .query_rewriters.llm_rewriter import LLMQueryRewriter
from ..services import ServiceRegistry
from ..llm.llm_service import LLMService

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
from ..logging.enhanced_logger import get_logger

logger = get_logger()

class SearchType(Enum):
    """Supported search types for knowledge base queries."""
    SEMANTIC = "semantic"
    KEYWORD = "keyword" 
    HYBRID = "hybrid"

# Use the Document class from the base module
Document = BaseDocument

class KnowledgeBase:
    """
    Universal knowledge base implementation with full functionality.
    
    Simple, powerful interface for document storage and retrieval with advanced features.
    All search types are universally supported by the framework.
    """
    
    # Class-level storage (replaces Registry)
    _knowledge_bases: Dict[str, 'KnowledgeBase'] = {}  # ID -> KnowledgeBase
    _name_to_id: Dict[str, str] = {}  # Name -> ID mapping
    _lock: Optional[asyncio.Lock] = None
    
    def __init__(
        self,
        name: str,
        description: str,
        source_paths: Optional[List[str]] = None,
        # Basic configuration
        tags: Optional[List[str]] = None,
        group: str = "Knowledge Bases",
        icon: str = "circle-stack",
        # Source configuration
        source_type: str = "file",
        chunk_size: int = 500,
        chunk_overlap: int = 50,
        # Search defaults
        search_type: str = "semantic",
        top_k: int = 5,
        similarity_threshold: float = 0.3,
        # Vector database configuration
        vector_db_type: str = "faiss",
        collection_name: Optional[str] = None,
        # Advanced features (initialization time)
        enable_reranking: bool = False,
        enable_query_rewriting: bool = False,
        reranker_model: str = "sentence-transformers/all-MiniLM-L6-v2",
        reranker_top_n: int = 10,
        # UI configuration
        icon_variant: str = "outline",
        icon_color: str = "blue",
        **kwargs
    ):
        """
        Initialize the knowledge base.
        
        Args:
            name: Knowledge base name
            description: Knowledge base description  
            source_paths: Paths to source files/directories
            tags: Optional tags for categorization
            group: UI group for organization
            icon: Icon name for UI display
            source_type: Type of source ("file", "pdf", "docx", "url")
            chunk_size: Size of text chunks for processing
            chunk_overlap: Overlap between chunks
            search_type: Default search type ("semantic", "keyword", "hybrid")
            top_k: Default number of results to return
            similarity_threshold: Minimum similarity score for results
            vector_db_type: Vector database type ("faiss", "chroma")
            collection_name: Name for vector database collection
            enable_reranking: Enable result reranking
            enable_query_rewriting: Enable query rewriting with LLM
            reranker_model: Model to use for reranking
            reranker_top_n: Max results to rerank
            icon_variant: Icon style ("outline", "solid")
            icon_color: Icon color for UI
        """
        # Basic properties
        self._id = str(uuid.uuid4())  # Generate unique ID
        self.name = name
        self.description = description
        self.tags = tags or []
        self.group = group
        self.icon = icon
        self.icon_variant = icon_variant
        self.icon_color = icon_color
        
        # Source configuration
        self.source_type = source_type
        self.source_paths = source_paths or []
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        
        # Search defaults
        self.search_type = self._validate_search_type(search_type)
        self.top_k = top_k
        self.similarity_threshold = similarity_threshold
        
        # Vector database configuration
        self.vector_db_type = vector_db_type
        self.collection_name = collection_name or name
        
        # Advanced features (initialization time)
        self.enable_reranking = enable_reranking
        self.enable_query_rewriting = enable_query_rewriting
        self.reranker_model = reranker_model
        self.reranker_top_n = reranker_top_n
        
        # Runtime state
        self._source = None
        self._embedder = None
        self._vector_db = None
        self._reranker = None
        self._query_rewriter = None
        self._initialized = False
        
        # Cache configuration
        self.cache_dir = os.path.join("uploads", ".cache", "knowledge")
        self.cache_path = os.path.join(self.cache_dir, self._get_config_hash())
        
        # Store source info for API compatibility
        self.source_info = {
            'source_paths': self.source_paths,
            'source_type': self.source_type,
            'chunk_size': self.chunk_size,
            'chunk_overlap': self.chunk_overlap,
            'last_updated': datetime.now(timezone.utc).isoformat()
        }
    
    def _validate_search_type(self, search_type: Union[str, SearchType]) -> SearchType:
        """Validate and normalize the search type."""
        if isinstance(search_type, str):
            # Handle legacy bm25 mapping
            if search_type == 'bm25':
                search_type = 'keyword'
            try:
                return SearchType(search_type)
            except ValueError:
                valid_types = [t.value for t in SearchType]
                raise ValueError(
                    f"Invalid search type '{search_type}'. Valid types: {valid_types}"
                )
        elif isinstance(search_type, SearchType):
            return search_type
        else:
            raise ValueError(f"Search type must be string or SearchType enum, got {type(search_type)}")
    
    def _get_config_hash(self) -> str:
        """Creates a hash of the config to use as a cache key."""
        source_paths = sorted(self.source_paths or [])
        hash_content = (
            f"{self._id}:{self.source_type}:{','.join(source_paths)}:"
            f"{self.chunk_size}:{self.chunk_overlap}:{self.vector_db_type}"
        )
        if self.enable_reranking:
            hash_content += f":rerank_{self.reranker_model}_{self.reranker_top_n}"
        if self.enable_query_rewriting:
            hash_content += ":rewrite_enabled"
        return hashlib.md5(hash_content.encode()).hexdigest()
    
    def _is_cache_valid(self) -> bool:
        """Checks if the cached index is up-to-date."""
        if not self.vector_db.index_exists(self.cache_path):
            return False

        # Check if any source file is newer than the cache file
        try:
            cache_mod_time = os.path.getmtime(f"{self.cache_path}.faiss")
            for path in self.source_paths:
                if os.path.exists(path) and os.path.getmtime(path) > cache_mod_time:
                    return False
        except (FileNotFoundError, OSError):
            return False

        return True
    
    def _create_vector_db(self) -> BaseVectorDB:
        """Factory method to create the appropriate vector DB."""
        if self.vector_db_type == "faiss":
            return FaissVectorDB()
        elif self.vector_db_type == "chroma":
            path = os.path.join("agent-server", ".chroma", self.name)
            return ChromaVectorDB(path=path, collection_name=self.collection_name, embedder=self.embedder)
        else:
            raise ValueError(f"Unsupported vector DB type: {self.vector_db_type}")

    def _create_source(self) -> BaseKnowledgeSource:
        """Factory method to create the appropriate knowledge source."""
        if not self.source_paths:
            raise ValueError(f"No source paths provided for knowledge base '{self.name}'")
            
        if self.source_type == "file":
            return FileKnowledgeSource(self.source_paths, self.chunk_size, self.chunk_overlap)
        elif self.source_type == "pdf":
            return PdfKnowledgeSource(self.source_paths, self.chunk_size, self.chunk_overlap)
        elif self.source_type == "docx":
            return DocxKnowledgeSource(self.source_paths, self.chunk_size, self.chunk_overlap)
        elif self.source_type == "url":
            return UrlKnowledgeSource(urls=self.source_paths, chunk_size=self.chunk_size, chunk_overlap=self.chunk_overlap)
        else:
            raise ValueError(f"Unsupported knowledge source type: {self.source_type}")
    
    @property
    def embedder(self):
        """Get the embedder, creating if needed."""
        if self._embedder is None:
            self._embedder = SentenceTransformerEmbedder()
        return self._embedder
    
    @property
    def source(self):
        """Get the knowledge source, creating if needed."""
        if self._source is None:
            self._source = self._create_source()
        return self._source
    
    @property
    def vector_db(self):
        """Get the vector database, creating if needed."""
        if self._vector_db is None:
            self._vector_db = self._create_vector_db()
        return self._vector_db
    
    @property
    def reranker(self):
        """Get the reranker, creating if needed."""
        if self._reranker is None and self.enable_reranking:
            self._reranker = SentenceTransformerReranker(model_name=self.reranker_model)
        return self._reranker
    
    @property
    def query_rewriter(self):
        """Get the query rewriter, creating if needed."""
        if self._query_rewriter is None and self.enable_query_rewriting:
            try:
                llm_service = ServiceRegistry.get('llm_service', LLMService)
                self._query_rewriter = LLMQueryRewriter(llm_service=llm_service)
            except ValueError:
                logger.warning("LLM service not available for query rewriting")
        return self._query_rewriter
    
    @property
    def id(self) -> str:
        """Get the unique ID of the knowledge base."""
        return self._id
    
    async def initialize(self) -> None:
        """
        Initialize the knowledge base (load embeddings, build vector DB).
        This method builds or loads the vector database from source files.
        """
        if self._initialized:
            return
        
        try:
            await self.build_or_load()
            self._initialized = True
            logger.info(f"Initialized knowledge base: {self.name}")
        except Exception as e:
            logger.error(f"Failed to initialize knowledge base '{self.name}': {e}", exc_info=True)
            raise
    
    async def build_or_load(self):
        """
        Loads the vector DB from cache if valid, otherwise builds it from source.
        """
        if self._is_cache_valid():
            logger.info(f"Loading knowledge base '{self.name}' from cache.")
            await self.vector_db.load(self.cache_path)
        else:
            logger.info(f"Building knowledge base '{self.name}' from source...")
            docs_to_embed: List[BaseDocument] = []
            
            # Load documents from source
            source_loader = self.source.load()
            async for doc in source_loader:  # type: ignore
                docs_to_embed.append(doc)

            if docs_to_embed:
                contents = [doc.content for doc in docs_to_embed]
                embeddings = await self.embedder.embed_documents(contents)
                await self.vector_db.add_documents(docs_to_embed, embeddings)
                await self.vector_db.save(self.cache_path)
                logger.info(f"Knowledge base '{self.name}' built and cached successfully.")
    
    async def search(
        self,
        query: str,
        # Search configuration (search-time features)
        top_k: Optional[int] = None,
        similarity_threshold: Optional[float] = None,
        search_type: Optional[Union[str, SearchType]] = None,
        # Advanced search features (search-time only)
        enable_query_rewrite: Optional[bool] = None,
        enable_query_expansion: bool = False,
        enable_hyde: bool = False,
        enable_surrounding_chunks: bool = False,
        neighboring_chunks_count: int = 0,
        # Filters and context
        metadata_filters: Optional[Dict] = None,
        **kwargs
    ) -> List[Document]:
        """
        Search the knowledge base and return matching documents.
        
        Args:
            query: Search query string
            top_k: Maximum number of results (uses instance default if None)
            similarity_threshold: Minimum similarity score (uses instance default if None)
            search_type: Type of search (uses instance default if None)
            enable_query_rewrite: Override KB-level query rewriting setting for this search (uses instance default if None)
            enable_query_expansion: Expand query with related terms (search-time feature)
            enable_hyde: Use HyDE (Hypothetical Document Embeddings) technique
            enable_surrounding_chunks: Include surrounding chunks in results
            neighboring_chunks_count: Number of neighboring chunks to include around each match (0 = disabled)
            metadata_filters: Filters for document metadata
            **kwargs: Additional search parameters
            
        Returns:
            List of matching documents
            
        Raises:
            ValueError: If search type is invalid
            PermissionError: If user lacks access
        """
        
        # Use instance defaults if not specified
        search_type = search_type or self.search_type
        top_k = top_k if top_k is not None else self.top_k
        similarity_threshold = similarity_threshold if similarity_threshold is not None else self.similarity_threshold
        
        # Auto-enable surrounding chunks if neighboring_chunks_count is specified
        if neighboring_chunks_count > 0:
            enable_surrounding_chunks = True
        
        # Validate and normalize search type
        validated_search_type = self._validate_search_type(search_type)
        
        # Ensure knowledge base is initialized
        if not self._initialized:
            await self.initialize()
        
        # Process query with search-time features
        final_query = query
        
        # Query rewriting (if enabled at initialization or per-search override)
        use_query_rewrite = enable_query_rewrite if enable_query_rewrite is not None else bool(self.query_rewriter)
        if use_query_rewrite and self.query_rewriter:
            final_query = await self.query_rewriter.rewrite(query, None)
        
        # Query expansion (search-time feature)
        if enable_query_expansion:
            final_query = await self._expand_query(final_query)
        
        # HyDE processing (search-time feature)
        if enable_hyde:
            final_query = await self._apply_hyde(query, final_query)

        # Search vector database
        query_embedding = await self.embedder.embed_query(final_query)
        
        # Handle different search types with appropriate threshold application
        if validated_search_type.value == "keyword":
            # For keyword-only search: use hybrid with BM25 emphasis, no similarity threshold
            # This ensures keyword results aren't filtered by semantic similarity thresholds
            results = await self.vector_db.search(
                query_embedding=query_embedding,
                top_k=top_k * 2,
                threshold=0.0,  # No similarity threshold for keyword search
                query=final_query,
                search_type="hybrid",
                context_window=neighboring_chunks_count if enable_surrounding_chunks else 0,
                metadata_filters=metadata_filters
            )
        elif validated_search_type.value == "semantic":
            # For semantic search: apply similarity threshold to filter low-quality results
            results = await self.vector_db.search(
                query_embedding=query_embedding,
                top_k=top_k * 2,
                threshold=similarity_threshold,
                query=final_query,
                search_type="semantic",
                context_window=neighboring_chunks_count if enable_surrounding_chunks else 0,
                metadata_filters=metadata_filters
            )
        else:  # hybrid search
            # For hybrid search: apply similarity threshold only to semantic results
            # BM25/keyword results are not filtered by similarity threshold (handled in vector DB)
            results = await self.vector_db.search(
                query_embedding=query_embedding,
                top_k=top_k * 2,
                threshold=similarity_threshold,  # Applied only to semantic results
                query=final_query,
                search_type="hybrid",
                context_window=neighboring_chunks_count if enable_surrounding_chunks else 0,
                metadata_filters=metadata_filters
            )
        
        # Convert results to Document format
        documents = []
        for i, result in enumerate(results):
            if isinstance(result, tuple) and len(result) == 2:
                # Result is (document, score) tuple
                old_doc, score = result
                # Extract metadata and preserve the source from vector DB
                original_metadata = getattr(old_doc, 'metadata', {})
                new_doc = Document(
                    id=getattr(old_doc, 'id', f"doc_{i}"),
                    content=old_doc.content,
                    metadata={
                        **original_metadata,
                        'score': float(score),
                        'knowledge_base': self.name,
                        'neighboring_chunks_applied': enable_surrounding_chunks
                        # Keep original 'source' from vector DB metadata
                    }
                )
                documents.append(new_doc)
            elif hasattr(result, 'content'):
                # Convert legacy Document to new Document
                existing_score = getattr(result, 'score', 0.0)
                original_metadata = getattr(result, 'metadata', {})
                new_doc = Document(
                    id=getattr(result, 'id', f"doc_{i}"),
                    content=result.content,
                    metadata={
                        **original_metadata,
                        'score': existing_score,
                        'knowledge_base': self.name,
                        'neighboring_chunks_applied': enable_surrounding_chunks
                        # Keep original 'source' from vector DB metadata
                    }
                )
                documents.append(new_doc)
            else:
                logger.warning(f"Unknown search result format: {type(result)}")
                continue
        
        # Rerank if enabled (initialization-time feature)
        if self.reranker and documents:
            documents = await self.reranker.rerank(final_query, documents)
            documents = documents[:self.reranker_top_n]
        
        return documents[:top_k]

    async def _expand_query(self, query: str) -> str:
        """
        Expand query with related terms using semantic similarity.
        
        This implementation uses a simple approach of generating query variations
        and selecting the most comprehensive one.
        """
        try:
            # Get LLM service directly from ServiceRegistry
            llm_service = ServiceRegistry.get('llm_service', LLMService)
            
            # Use LLM to expand the query with related terms
            expansion_prompt = f"""
            Expand the following search query with related terms and concepts that would help find relevant documents.
            Return only the expanded query, no explanations.
            
            Original query: {query}
            
            Expanded query:"""
            
            completion = await llm_service.create_chat_completion(
                messages=[{"role": "user", "content": expansion_prompt}],
                model="gpt-4o-mini",
                temperature=0.3,
                stream=False
            )
            
            if completion and hasattr(completion, 'choices') and completion.choices:
                expanded_query = completion.choices[0].message.content.strip()
                
                # If expansion looks reasonable, use it; otherwise fall back to original
                if expanded_query and len(expanded_query) > len(query) and len(expanded_query) < len(query) * 3:
                    logger.debug(f"Query expanded from '{query}' to '{expanded_query}'")
                    return expanded_query
                else:
                    logger.debug(f"Query expansion produced invalid result, using original query")
                    return query
            else:
                logger.debug("LLM service returned invalid completion for query expansion")
                return query
                
        except Exception as e:
            logger.warning(f"Error during query expansion: {e}")
            return query
    
    async def _apply_hyde(self, original_query: str, current_query: str) -> str:
        """
        Apply HyDE (Hypothetical Document Embeddings) technique.
        
        Generate a hypothetical answer to the query and use it to improve retrieval.
        """
        try:
            # Get LLM service directly from ServiceRegistry
            llm_service = ServiceRegistry.get('llm_service', LLMService)
            
            # Generate hypothetical document that would answer the query
            hyde_prompt = f"""
            Write a brief, factual passage that would answer the following question.
            Write as if you're from a relevant document or knowledge source.
            Keep it concise but informative (2-3 sentences).
            
            Question: {original_query}
            
            Hypothetical passage:"""
            
            completion = await llm_service.create_chat_completion(
                messages=[{"role": "user", "content": hyde_prompt}],
                model="gpt-4o-mini",
                temperature=0.3,
                stream=False
            )
            
            if completion and hasattr(completion, 'choices') and completion.choices:
                hypothetical_doc = completion.choices[0].message.content.strip()
                
                # Combine original query with hypothetical document for better retrieval
                if hypothetical_doc and len(hypothetical_doc) > 20:
                    combined_query = f"{current_query} {hypothetical_doc}"
                    logger.debug(f"HyDE applied: generated hypothetical document of {len(hypothetical_doc)} characters")
                    return combined_query
                else:
                    logger.debug("HyDE generated insufficient content, using original query")
                    return current_query
            else:
                logger.debug("LLM service returned invalid completion for HyDE")
                return current_query
                
        except Exception as e:
            logger.warning(f"Error during HyDE processing: {e}")
            return current_query

    async def search_multiple_queries(
        self,
        queries: List[str],
        **kwargs
    ) -> List[Document]:
        """
        Search with multiple queries, merge and deduplicate results.
        
        Args:
            queries: List of search queries
            **kwargs: Search parameters passed to each search
            
        Returns:
            Merged and deduplicated results from all queries
        """
        all_results = []
        for query in queries:
            results = await self.search(query, **kwargs)
            all_results.extend(results)
        return self._deduplicate_results(all_results)
    
    def _deduplicate_results(self, documents: List[Document]) -> List[Document]:
        """Remove duplicate documents based on content similarity."""
        if not documents:
            return []
        
        seen_content = set()
        unique_docs = []
        
        for doc in documents:
            content_hash = hash(doc.content.strip().lower())
            if content_hash not in seen_content:
                seen_content.add(content_hash)
                unique_docs.append(doc)
        
        return unique_docs
    
    def to_dict(self) -> Dict[str, Any]:
        """Serialize KB metadata for LLM discovery and UI display."""
        return {
            "name": self.name,
            "description": self.description,
            "tags": self.tags,
            "group": self.group,
            "icon": self.icon,
            "icon_variant": self.icon_variant,
            "icon_color": self.icon_color,
            # Core search configuration at top level
            "search_type": self.search_type.value,
            "top_k": self.top_k,
            "similarity_threshold": self.similarity_threshold,
            # Source configuration at top level
            "source_type": self.source_type,
            "vector_db_type": self.vector_db_type,
            "chunk_size": self.chunk_size,
            "chunk_overlap": self.chunk_overlap,
            # Capabilities for frontend
            "capabilities": {
                "search_types": ["semantic", "keyword", "hybrid"],
                "features": {
                    "reranking": self.enable_reranking,
                    "query_rewriting": self.enable_query_rewriting,
                    "query_expansion": True,
                    "hyde": True,
                    "surrounding_chunks": True
                }
            },
        }
    
    def __str__(self) -> str:
        """String representation of the knowledge base."""
        return f"KnowledgeBase(name='{self.name}', search_type='{self.search_type.value}')"
    
    def __repr__(self) -> str:
        """Detailed string representation."""
        return f"KnowledgeBase(name='{self.name}', description='{self.description}', group='{self.group}')"
    
    def get_stats(self) -> Dict[str, Any]:
        """Get comprehensive statistics for this knowledge base."""
        try:
            stats = {
                "total_documents": 0,
                "total_chunks": 0,
                "status": "unknown",
                "initialized": self._initialized,
                "last_updated": self.source_info.get("last_updated"),
                "index_size_mb": 0.0,
                "avg_chunk_size": 0
            }
            
            # Get document count from vector database if available
            if self._initialized and self._vector_db:
                try:
                    # Try different ways to get document count based on VDB type
                    if hasattr(self._vector_db, 'doc_map'):
                        doc_map = getattr(self._vector_db, 'doc_map', None)
                        if doc_map:
                            all_docs = list(doc_map.values())
                            stats["total_documents"] = len(all_docs)
                            stats["total_chunks"] = len(all_docs)
                            
                            if all_docs:
                                total_content_length = sum(len(doc.content) for doc in all_docs)
                                stats["avg_chunk_size"] = total_content_length // len(all_docs)
                                stats["index_size_mb"] = round(total_content_length / (1024 * 1024), 2)
                    
                    elif hasattr(self._vector_db, 'index'):
                        # FAISS index
                        index = getattr(self._vector_db, 'index', None)
                        if index and hasattr(index, 'ntotal'):
                            stats["total_documents"] = index.ntotal
                            stats["total_chunks"] = index.ntotal
                    
                    elif hasattr(self._vector_db, 'collection'):
                        # ChromaDB collection
                        try:
                            collection = getattr(self._vector_db, 'collection', None)
                            if collection and hasattr(collection, 'count'):
                                count_result = collection.count()
                                stats["total_documents"] = count_result
                                stats["total_chunks"] = count_result
                        except Exception:
                            pass
                    
                    stats["status"] = "ready"
                except Exception as e:
                    logger.warning(f"Error getting stats from vector DB: {e}")
                    stats["status"] = "error"
            else:
                stats["status"] = "not_initialized"
            
            return stats
            
        except Exception as e:
            logger.error(f"Error getting stats for KB '{self.name}': {e}", exc_info=True)
            return {
                "total_documents": 0,
                "total_chunks": 0,
                "status": "error",
                "initialized": False,
                "error": str(e)
            }
    
    # ===================================================================
    # Registry Methods
    # ===================================================================
    
    @classmethod
    async def register(
        cls, 
        knowledge_base: 'KnowledgeBase',
        auto_initialize: bool = True
    ) -> None:
        """Register a knowledge base in the global registry."""
        # Initialize lock if needed
        if cls._lock is None:
            cls._lock = asyncio.Lock()
        
        async with cls._lock:
            # Store by ID as primary key
            kb_id = knowledge_base.id
            kb_name = knowledge_base.name
            
            if kb_id in cls._knowledge_bases:
                logger.warning(f"Knowledge base ID '{kb_id}' already registered, overwriting")
            
            if kb_name in cls._name_to_id:
                old_id = cls._name_to_id[kb_name]
                if old_id != kb_id:
                    logger.warning(f"Knowledge base name '{kb_name}' was mapped to different ID, updating mapping")
            
            cls._knowledge_bases[kb_id] = knowledge_base
            cls._name_to_id[kb_name] = kb_id
            
            if auto_initialize and hasattr(knowledge_base, 'initialize'):
                try:
                    await knowledge_base.initialize()
                    logger.debug(f"Initialized knowledge base: {kb_name} (ID: {kb_id})")
                except Exception as e:
                    logger.warning(f"Failed to initialize knowledge base '{kb_name}': {e}")
            
            logger.info(f"Registered knowledge base: {kb_name} (ID: {kb_id})")
    
    @classmethod
    def get_all(cls) -> List['KnowledgeBase']:
        """Get all knowledge bases as a list of KnowledgeBase instances."""
        return list(cls._knowledge_bases.values())
    
    @classmethod
    def get_by_name(cls, name: str) -> Optional['KnowledgeBase']:
        """Get a specific knowledge base by name."""
        kb_id = cls._name_to_id.get(name)
        if kb_id is None:
            return None
        return cls._knowledge_bases.get(kb_id)
    
    @classmethod
    def get_by_id(cls, id: str) -> Optional['KnowledgeBase']:
        """Get a specific knowledge base by ID."""
        return cls._knowledge_bases.get(id)
    
    @classmethod
    def clear(cls) -> None:
        """Clear all registered knowledge bases."""
        cls._knowledge_bases.clear()
        cls._name_to_id.clear()
    
    @classmethod
    def count(cls) -> int:
        """Get the number of registered knowledge bases."""
        return len(cls._knowledge_bases)
    
    @classmethod
    def is_registered(cls, name: str) -> bool:
        """Check if a knowledge base is registered."""
        return name in cls._name_to_id
    
    @classmethod
    async def search_all(
        cls,
        query: str,
        exclude_kbs: Optional[List[str]] = None,
        **search_kwargs
    ) -> Dict[str, List[Document]]:
        """Search all registered knowledge bases and return results by KB name."""
        exclude_kbs = exclude_kbs or []
        results = {}
        
        search_tasks = []
        kb_names = []
        
        for id, kb in cls._knowledge_bases.items():
            if kb.name not in exclude_kbs:
                search_tasks.append(kb.search(query, **search_kwargs))
                kb_names.append(kb.name)
        
        if search_tasks:
            search_results = await asyncio.gather(*search_tasks, return_exceptions=True)
            
            for name, result in zip(kb_names, search_results):
                if isinstance(result, Exception):
                    logger.warning(f"Search failed for KB '{name}': {result}")
                    results[name] = []
                else:
                    results[name] = result
        
        return results

    # ===================================================================
    # Discovery API  
    # ===================================================================
    
    @classmethod
    def list(cls, search_params: Optional[Dict[str, str]] = None) -> List['KnowledgeBase']:
        """
        List all knowledge bases with optional filtering.
        
        Args:
            search_params: Optional filtering parameters:
                - 'name': Filter by knowledge base name (substring match)
                - 'description': Filter by description (substring match)  
                - 'tags': Filter by tags (comma-separated list)
                - 'group': Filter by group (exact match)
                
        Returns:
            List of KnowledgeBase instances
            
        Examples:
            # Get all knowledge bases
            all_kbs = KnowledgeBase.list()
            
            # Filter by name
            docs_kbs = KnowledgeBase.list(search_params={'name': 'documentation'})
            
            # Filter by tags
            ai_kbs = KnowledgeBase.list(search_params={'tags': 'ai,machine-learning'})
            
            # Multiple filters
            filtered = KnowledgeBase.list(search_params={
                'name': 'docs',
                'group': 'Internal Knowledge'
            })
        """
        # Start with all knowledge bases from class storage
        all_kbs = cls.get_all()
        
        if not search_params:
            return all_kbs
        
        filtered_kbs = all_kbs
        
        # Apply name filter
        if 'name' in search_params:
            name_filter = search_params['name'].lower()
            filtered_kbs = [kb for kb in filtered_kbs if name_filter in kb.name.lower()]
        
        # Apply description filter
        if 'description' in search_params:
            desc_filter = search_params['description'].lower()
            filtered_kbs = [kb for kb in filtered_kbs if desc_filter in kb.description.lower()]
        
        # Apply tags filter
        if 'tags' in search_params:
            tag_filters = [tag.strip().lower() for tag in search_params['tags'].split(',')]
            filtered_kbs = [
                kb for kb in filtered_kbs 
                if kb.tags and any(
                    any(tag_filter in kb_tag.lower() for kb_tag in kb.tags)
                    for tag_filter in tag_filters
                )
            ]
        
        # Apply group filter
        if 'group' in search_params:
            group_filter = search_params['group']
            filtered_kbs = [kb for kb in filtered_kbs if kb.group == group_filter]
        
        return filtered_kbs
    
    @classmethod
    def get(cls, id: str) -> Optional['KnowledgeBase']:
        """
        Get a specific knowledge base by ID or name.
        
        Args:
            knowledge_base_id: The knowledge base ID or name
            
        Returns:
            KnowledgeBase instance or None if not found
            
        Examples:
            # Get by ID (preferred)
            kb = KnowledgeBase.get('550e8400-e29b-41d4-a716-446655440000')
            # Get by name (backward compatibility)
            kb = KnowledgeBase.get('technical_docs')
            if kb:
                logger.debug(f"Found KB: {kb.name} (ID: {kb.id})")
        """
        # Try by ID first (preferred method)
        kb = cls.get_by_id(id)
        if kb is not None:
            return kb
        
        # Fallback to name lookup for backward compatibility
        return cls.get_by_name(id) 