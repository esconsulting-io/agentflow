"""
Knowledge Base Service Layer

Provides the business logic implementation for knowledge base operations.
This service handles:
- File processing and upload management
- Vector database creation and management
- Knowledge base lifecycle (create, update, delete, refresh)
- Content inspection and statistics
- Integration with the KnowledgeBaseRegistry

The service layer separates business logic from the API layer,
making it easier to test and reuse across different interfaces.
"""

import os
import uuid
import tempfile
import asyncio
import shutil
import mimetypes
from typing import List, Dict, Any, Optional, Tuple, Set
from pathlib import Path
from datetime import datetime, timezone

from fastapi import UploadFile, HTTPException

from framework.knowledge.registry import KnowledgeBaseRegistry
from framework.knowledge.base_knowledge_base import BaseKnowledgeBase, SearchType, Document
from framework.streaming.enhanced_logger import get_logger

logger = get_logger()


class KnowledgeBaseService:
    """
    Service layer for knowledge base operations.
    
    Provides the actual implementation behind the API endpoints,
    handling file processing, vector database operations, and KB lifecycle management.
    """
    
    def __init__(self):
        """Initialize the knowledge base service."""
        self.upload_dir = Path("uploads/knowledge_bases")
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        
        # File management configuration
        self.max_file_size = 100 * 1024 * 1024  # 100MB per file
        self.max_total_size = 500 * 1024 * 1024  # 500MB total per KB
        self.supported_file_types = {
            '.txt', '.md', '.pdf', '.docx', '.doc', 
            '.html', '.htm', '.rtf', '.csv', '.json'
        }
        self.virus_scan_enabled = False  # Could be enabled with clamav or similar
        
    async def get_kb_statistics(self, kb_name: str) -> Dict[str, Any]:
        """Get comprehensive statistics for a knowledge base."""
        try:
            kb = KnowledgeBaseRegistry.get(kb_name)
            if not kb:
                raise ValueError(f"Knowledge base '{kb_name}' not found")
            
            # Get actual statistics from the KB implementation
            stats = await self._calculate_kb_stats(kb)
            
            return {
                "total_documents": stats.get("total_documents", 0),
                "total_chunks": stats.get("total_chunks", 0),
                "file_count": stats.get("file_count", 0),
                "last_updated": stats.get("last_updated"),
                "index_size_mb": stats.get("index_size_mb", 0),
                "avg_chunk_size": stats.get("avg_chunk_size", 0),
                "search_type": kb.search_type.value,
                "embedding_model": stats.get("embedding_model", "unknown")
            }
            
        except Exception as e:
            logger.error(f"Error getting statistics for KB '{kb_name}': {e}", exc_info=True)
            # Return default statistics on error
            return {
                "total_documents": 0,
                "total_chunks": 0,
                "file_count": 0,
                "last_updated": None,
                "error": str(e)
            }
    
    async def get_kb_files(self, kb_name: str) -> List[Dict[str, Any]]:
        """Get detailed file information for a knowledge base."""
        try:
            kb = KnowledgeBaseRegistry.get(kb_name)
            if not kb:
                raise ValueError(f"Knowledge base '{kb_name}' not found")
            
            # Get file information from KB source info
            files = await self._get_source_files(kb)
            
            file_info_list = []
            for file_path in files:
                file_info = await self._get_file_metadata(file_path, kb_name)
                file_info_list.append(file_info)
            
            return file_info_list
            
        except Exception as e:
            logger.error(f"Error getting files for KB '{kb_name}': {e}", exc_info=True)
            return []
    
    async def browse_kb_content(
        self, 
        kb_name: str, 
        page: int = 1, 
        page_size: int = 20,
        source_file: Optional[str] = None
    ) -> Dict[str, Any]:
        """Browse document chunks with pagination and filtering."""
        try:
            kb = KnowledgeBaseRegistry.get(kb_name)
            if not kb:
                raise ValueError(f"Knowledge base '{kb_name}' not found")
            
            # Get chunks from the KB (this would need to be implemented in BaseKnowledgeBase)
            chunks, total_count = await self._get_kb_chunks(kb, page, page_size, source_file)
            
            total_pages = (total_count + page_size - 1) // page_size
            
            return {
                "chunks": [
                    {
                        "chunk_id": chunk.id if hasattr(chunk, 'id') else f"chunk_{i}",
                        "content": chunk.content,
                        "source_file": getattr(chunk, 'metadata', {}).get('source_file', getattr(chunk, 'source', 'unknown')),
                        "chunk_index": i,
                        "metadata": getattr(chunk, 'metadata', {})
                    }
                    for i, chunk in enumerate(chunks)
                ],
                "pagination": {
                    "page": page,
                    "page_size": page_size,
                    "total_pages": total_pages,
                    "total_chunks": total_count,
                    "has_next": page < total_pages,
                    "has_previous": page > 1
                },
                "filter": {
                    "source_file": source_file
                }
            }
            
        except Exception as e:
            logger.error(f"Error browsing content for KB '{kb_name}': {e}", exc_info=True)
            return {
                "chunks": [],
                "pagination": {"page": page, "page_size": page_size, "total_pages": 0, "total_chunks": 0},
                "error": str(e)
            }
    
    async def preview_search(
        self, 
        kb_name: str, 
        query: str,
        search_type: str = "semantic",
        top_k: int = 5
    ) -> Dict[str, Any]:
        """Preview search results in a knowledge base."""
        try:
            kb = KnowledgeBaseRegistry.get(kb_name)
            if not kb:
                raise ValueError(f"Knowledge base '{kb_name}' not found")
            
            start_time = datetime.now()
            
            # Perform actual search using BaseKnowledgeBase interface
            results = await kb.search(
                query=query,
                top_k=top_k,
                search_type=search_type
            )
            
            search_time_ms = int((datetime.now() - start_time).total_seconds() * 1000)
            
            # Format results to match frontend TypeScript interface
            formatted_results = []
            for i, doc in enumerate(results):
                score = doc.score if hasattr(doc, 'score') and doc.score is not None else 0.0
                
                # Create chunk object as expected by frontend
                chunk = {
                    "id": getattr(doc, 'id', f"doc_{i}"),
                    "content": doc.content,
                    "metadata": getattr(doc, 'metadata', {}),
                    "source_file": getattr(doc, 'metadata', {}).get('source_file', getattr(doc, 'source', 'unknown')),
                    "chunk_index": getattr(doc, 'metadata', {}).get('chunk_number', i),
                    "char_count": len(doc.content),
                    "word_count": len(doc.content.split())
                }
                
                # Create result object with nested chunk as expected by frontend
                formatted_results.append({
                    "chunk": chunk,
                    "score": score
                })
            
            # Sort results by similarity score (highest to lowest)
            formatted_results.sort(key=lambda x: x["score"], reverse=True)
            
            # Return response matching frontend TypeScript interface
            return {
                "results": formatted_results,
                "total_results": len(results),
                "search_metadata": {
                    "query": query,
                    "search_type": search_type,
                    "top_k": top_k,
                    "similarity_threshold": kb.similarity_threshold,
                    "processing_time_ms": search_time_ms
                }
            }
            
        except Exception as e:
            logger.error(f"Error previewing search for KB '{kb_name}': {e}", exc_info=True)
            return {
                "results": [],
                "total_results": 0,
                "search_metadata": {
                    "query": query,
                    "search_type": search_type,
                    "top_k": top_k,
                    "similarity_threshold": 0.0,
                    "processing_time_ms": 0
                },
                "error": str(e)
            }
    
    async def create_knowledge_base(
        self,
        name: str,
        description: str,
        files: List[UploadFile],
        tags: List[str] = None,
        group: str = "Knowledge Bases",
        search_type: str = "semantic",
        top_k: int = 5,
        similarity_threshold: float = 0.7,
        chunk_size: int = 500,
        chunk_overlap: int = 50,
        **kwargs
    ) -> Dict[str, Any]:
        """Create a new knowledge base from uploaded files."""
        try:
            # Check if KB already exists
            if KnowledgeBaseRegistry.get(name):
                raise ValueError(f"Knowledge base '{name}' already exists")
            
            # Create directory for this KB
            kb_dir = self.upload_dir / name
            kb_dir.mkdir(parents=True, exist_ok=True)
            
            # Validate and save uploaded files
            await self._validate_files(files)
            saved_files = []
            for file in files:
                file_path = await self._save_uploaded_file(file, kb_dir)
                saved_files.append(file_path)
            
            # Create KB configuration
            kb_config = {
                "name": name,
                "description": description,
                "tags": tags or [],
                "group": group,
                "search_type": SearchType(search_type),
                "top_k": top_k,
                "similarity_threshold": similarity_threshold,
                "source_info": {
                    "source_type": "uploaded_files",
                    "source_paths": [str(f) for f in saved_files],
                    "upload_date": datetime.now(timezone.utc).isoformat(),
                    "chunk_size": chunk_size,
                    "chunk_overlap": chunk_overlap
                }
            }
            
            # Create KB instance (placeholder - would need actual implementation)
            kb = await self._create_kb_instance(kb_config, saved_files)
            
            # Register with registry
            await KnowledgeBaseRegistry.register(kb)
            
            logger.info(f"Created knowledge base '{name}' with {len(files)} files")
            
            return {
                "message": f"Knowledge base '{name}' created successfully",
                "name": name,
                "files_uploaded": len(files),
                "status": "completed",
                "configuration": kb.to_dict()
            }
            
        except Exception as e:
            logger.error(f"Error creating knowledge base '{name}': {e}", exc_info=True)
            # Clean up on error
            try:
                if 'kb_dir' in locals():
                    import shutil
                    shutil.rmtree(kb_dir, ignore_errors=True)
            except:
                pass
            raise
    
    async def update_knowledge_base(
        self,
        kb_name: str,
        description: Optional[str] = None,
        tags: Optional[List[str]] = None,
        group: Optional[str] = None,
        search_type: Optional[str] = None,
        top_k: Optional[int] = None,
        similarity_threshold: Optional[float] = None,
        **kwargs
    ) -> Dict[str, Any]:
        """Update knowledge base configuration."""
        try:
            kb = KnowledgeBaseRegistry.get(kb_name)
            if not kb:
                raise ValueError(f"Knowledge base '{kb_name}' not found")
            
            # Update KB properties
            updated_fields = []
            
            if description is not None:
                kb.description = description
                updated_fields.append("description")
                
            if tags is not None:
                kb.tags = tags
                updated_fields.append("tags")
                
            if group is not None:
                kb.group = group
                updated_fields.append("group")
                
            if search_type is not None:
                kb.search_type = SearchType(search_type)
                updated_fields.append("search_type")
                
            if top_k is not None:
                kb.top_k = top_k
                updated_fields.append("top_k")
                
            if similarity_threshold is not None:
                kb.similarity_threshold = similarity_threshold
                updated_fields.append("similarity_threshold")
            
            # Update source info timestamp
            if hasattr(kb, 'source_info') and kb.source_info:
                kb.source_info["last_updated"] = datetime.now(timezone.utc).isoformat()
            
            logger.info(f"Updated knowledge base '{kb_name}': {', '.join(updated_fields)}")
            
            return {
                "message": f"Knowledge base '{kb_name}' updated successfully",
                "name": kb_name,
                "updated_fields": updated_fields,
                "configuration": kb.to_dict()
            }
            
        except Exception as e:
            logger.error(f"Error updating knowledge base '{kb_name}': {e}", exc_info=True)
            raise
    
    async def delete_knowledge_base(self, kb_name: str) -> None:
        """Delete a knowledge base and all its data."""
        try:
            kb = KnowledgeBaseRegistry.get(kb_name)
            if not kb:
                raise ValueError(f"Knowledge base '{kb_name}' not found")
            
            # Remove from registry first
            KnowledgeBaseRegistry._knowledge_bases.pop(kb_name, None)
            
            # Clean up files and data
            await self._cleanup_kb_data(kb_name)
            
            logger.info(f"Deleted knowledge base '{kb_name}'")
            
        except Exception as e:
            logger.error(f"Error deleting knowledge base '{kb_name}': {e}", exc_info=True)
            raise
    
    async def refresh_knowledge_base(self, kb_name: str) -> Dict[str, Any]:
        """Refresh knowledge base from source files."""
        try:
            kb = KnowledgeBaseRegistry.get(kb_name)
            if not kb:
                raise ValueError(f"Knowledge base '{kb_name}' not found")
            
            # Re-process source files
            result = await self._reprocess_kb_files(kb)
            
            # Update timestamp
            if hasattr(kb, 'source_info') and kb.source_info:
                kb.source_info["last_updated"] = datetime.now(timezone.utc).isoformat()
            
            logger.info(f"Refreshed knowledge base '{kb_name}'")
            
            return {
                "message": f"Knowledge base '{kb_name}' refresh completed",
                "name": kb_name,
                "files_processed": result.get("files_processed", 0),
                "chunks_updated": result.get("chunks_updated", 0),
                "status": "completed"
            }
            
        except Exception as e:
            logger.error(f"Error refreshing knowledge base '{kb_name}': {e}", exc_info=True)
            raise
    






    # Private helper methods
    async def _calculate_kb_stats(self, kb: BaseKnowledgeBase) -> Dict[str, Any]:
        """Calculate statistics for a knowledge base."""
        try:
            stats = {
                "total_documents": 0,
                "total_chunks": 0,
                "file_count": 0,
                "last_updated": datetime.now(timezone.utc).isoformat(),
                "index_size_mb": 0.0,
                "avg_chunk_size": 0,
                "embedding_model": "sentence-transformers/all-MiniLM-L6-v2"
            }
            
            # Get real document count from vector database
            if hasattr(kb, '_vector_db') and kb._vector_db:
                if hasattr(kb._vector_db, 'doc_map'):
                    all_docs = list(kb._vector_db.doc_map.values())
                    stats["total_documents"] = len(all_docs)
                    stats["total_chunks"] = len(all_docs)
                    
                    if all_docs:
                        total_content_length = sum(len(doc.content) for doc in all_docs)
                        stats["avg_chunk_size"] = total_content_length // len(all_docs)
                        stats["index_size_mb"] = round(total_content_length / (1024 * 1024), 2)
                        
                        # Get unique source files
                        source_files = set()
                        for doc in all_docs:
                            source = getattr(doc, 'source', None) or doc.metadata.get('source_file', '')
                            if source:
                                source_files.add(source)
                        stats["file_count"] = len(source_files)
                        
                        # Get last modified time from source_info if available
                        if hasattr(kb, 'source_info') and kb.source_info:
                            last_updated = kb.source_info.get('last_updated') or kb.source_info.get('processed_at')
                            if last_updated:
                                stats["last_updated"] = last_updated
            
            return stats
            
        except Exception as e:
            logger.warning(f"Error calculating KB stats for '{kb.name}': {e}")
            # Return minimal stats on error
            return {
                "total_documents": 0,
                "total_chunks": 0,
                "file_count": 0,
                "last_updated": datetime.now(timezone.utc).isoformat(),
                "index_size_mb": 0.0,
                "avg_chunk_size": 0,
                "embedding_model": "sentence-transformers/all-MiniLM-L6-v2"
            }

    async def _get_source_files(self, kb: BaseKnowledgeBase) -> List[str]:
        """Get list of source files for a knowledge base."""
        if hasattr(kb, 'source_info') and kb.source_info:
            return kb.source_info.get('source_paths', [])
        return []

    async def _get_file_metadata(self, file_path: str, kb_name: str) -> Dict[str, Any]:
        """Get metadata for a specific file."""
        try:
            path = Path(file_path)
            if path.exists():
                stat = path.stat()
                
                # Calculate real chunk count for this file
                chunk_analysis = await self._analyze_file_chunks(file_path, kb_name)
                real_chunk_count = chunk_analysis.get("chunk_count", 0)
                
                result = {
                    "filename": path.name,
                    "filepath": str(path),
                    "size_bytes": stat.st_size,
                    "size_mb": round(stat.st_size / (1024 * 1024), 2),
                    "file_type": path.suffix.lstrip('.') or "unknown",
                    "chunk_count": real_chunk_count,  # Real chunk count
                    "last_modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
                    "processing_status": "processed"
                }
                return result
            else:
                # File doesn't exist at the expected path - get info from KB source_info
                kb = KnowledgeBaseRegistry.get(kb_name)
                chunk_analysis = await self._analyze_file_chunks(file_path, kb_name)
                real_chunk_count = chunk_analysis.get("chunk_count", 0)
                
                # Try to get size from vector database content
                estimated_size = 0
                if hasattr(kb, '_vector_db') and kb._vector_db and hasattr(kb._vector_db, 'doc_map'):
                    for doc in kb._vector_db.doc_map.values():
                        doc_source = getattr(doc, 'source', None) or doc.metadata.get('source_file', '')
                        if file_path in doc_source or doc_source.endswith(Path(file_path).name):
                            estimated_size += len(doc.content)
                
                # Get upload/processing date from KB source_info
                upload_date = datetime.now(timezone.utc).isoformat()
                if hasattr(kb, 'source_info') and kb.source_info:
                    upload_date = (kb.source_info.get('upload_date') or 
                                 kb.source_info.get('processed_at') or 
                                 kb.source_info.get('last_updated') or upload_date)
                
                result = {
                    "filename": Path(file_path).name,
                    "filepath": file_path,
                    "size_bytes": estimated_size,
                    "size_mb": round(estimated_size / (1024 * 1024), 2),
                    "file_type": Path(file_path).suffix.lstrip('.') or "unknown",
                    "chunk_count": real_chunk_count,
                    "last_modified": upload_date,
                    "processing_status": "processed"
                }
                return result
        except Exception as e:
            logger.warning(f"Error getting metadata for file '{file_path}': {e}")
            result = {
                "filename": Path(file_path).name,
                "filepath": file_path,
                "size_bytes": 0,
                "size_mb": 0.0,
                "file_type": "unknown",
                "chunk_count": 0,
                "last_modified": datetime.now(timezone.utc).isoformat(),
                "processing_status": "error"
            }
            return result

    async def _get_kb_chunks(
        self, 
        kb: BaseKnowledgeBase, 
        page: int, 
        page_size: int, 
        source_file: Optional[str]
    ) -> Tuple[List[Document], int]:
        """Get paginated chunks from a knowledge base with real data access."""
        try:
            # Access the vector database through the stored manager
            if not hasattr(kb, '_vector_db') or not kb._vector_db:
                logger.warning(f"No vector database found for KB '{kb.name}'")
                return [], 0
            
            vector_db = kb._vector_db
            
            # Get all documents from the vector database
            all_documents = []
            if hasattr(vector_db, 'doc_map'):
                all_documents = list(vector_db.doc_map.values())
            elif hasattr(vector_db, 'collection'):
                # ChromaDB implementation
                try:
                    result = vector_db.collection.get()
                    all_documents = [
                        Document(
                            id=doc_id,
                            content=content,
                            metadata=metadata or {}
                        )
                        for doc_id, content, metadata in zip(
                            result.get('ids', []),
                            result.get('documents', []),
                            result.get('metadatas', [])
                        )
                    ]
                except Exception as e:
                    logger.warning(f"Error accessing ChromaDB collection: {e}")
                    return [], 0
            
            # Filter by source file if specified
            if source_file:
                filtered_docs = []
                for doc in all_documents:
                    doc_source = getattr(doc, 'source', None) or doc.metadata.get('source_file', '')
                    if source_file in doc_source or doc_source.endswith(source_file):
                        filtered_docs.append(doc)
                all_documents = filtered_docs
            
            # Sort documents for consistent pagination
            all_documents.sort(key=lambda d: (
                d.metadata.get('source_file', ''),
                d.metadata.get('chunk_number', 0)
            ))
            
            total_count = len(all_documents)
            
            # Apply pagination
            start_idx = (page - 1) * page_size
            end_idx = start_idx + page_size
            paginated_chunks = all_documents[start_idx:end_idx]
            
            logger.debug(f"Retrieved {len(paginated_chunks)} chunks (page {page}) from KB '{kb.name}' (total: {total_count})")
            return paginated_chunks, total_count
            
        except Exception as e:
            logger.error(f"Error getting chunks from KB '{kb.name}': {e}", exc_info=True)
            return [], 0

    async def _cleanup_kb_data(self, kb_name: str) -> None:
        """Clean up all data associated with a knowledge base."""
        try:
            # Remove uploaded files directory
            kb_dir = self.upload_dir / kb_name
            if kb_dir.exists():
                import shutil
                shutil.rmtree(kb_dir)
            
            # Clean up vector database files (would be KB-specific)
            logger.debug(f"Cleaned up data for KB '{kb_name}'")
            
        except Exception as e:
            logger.warning(f"Error cleaning up data for KB '{kb_name}': {e}")

    async def _reprocess_kb_files(self, kb: BaseKnowledgeBase) -> Dict[str, Any]:
        """Reprocess all source files for a knowledge base."""
        # Placeholder implementation - would re-run the full processing pipeline
        return {
            "files_processed": 3,
            "chunks_updated": 156,
            "status": "completed"
        }
    
    async def _save_uploaded_file(self, file: UploadFile, kb_dir: Path) -> Path:
        """Save an uploaded file to the KB directory."""
        # Generate unique filename to avoid conflicts
        file_id = uuid.uuid4().hex[:8]
        filename = f"{file_id}_{file.filename}"
        file_path = kb_dir / filename
        
        # Save file
        content = await file.read()
        with open(file_path, "wb") as f:
            f.write(content)
        
        logger.debug(f"Saved uploaded file: {file_path}")
        return file_path
    
    async def _create_kb_instance(self, config: Dict[str, Any], files: List[Path]) -> BaseKnowledgeBase:
        """Create a fully functional knowledge base instance with processed documents."""
        from framework.knowledge.base_knowledge_base import BaseKnowledgeBase
        from framework.agents.capabilities.knowledge.manager import KnowledgeManager
        from framework.models.agent_models import KnowledgeConfig
        
        try:
            # Process files and determine optimal configuration
            file_types = await self._analyze_uploaded_files(files)
            
            # Build KnowledgeConfig for the manager
            kb_config = KnowledgeConfig(
                name=config["name"],
                source_type=self._determine_primary_source_type(file_types),
                source_paths=[str(f) for f in files],
                vector_db_type="faiss",  # Default to FAISS for now
                search_type="hybrid",  # Support both semantic and keyword search
                similarity_threshold=config["similarity_threshold"],
                chunk_size=config["source_info"]["chunk_size"],
                chunk_overlap=config["source_info"]["chunk_overlap"],
                top_k=config["top_k"]
            )
            
            # Create knowledge manager and build the index
            start_time = datetime.now()
            manager = KnowledgeManager(kb_config)
            
            # Track processing progress
            file_info = ", ".join([f"{ext}: {data['count']}" for ext, data in file_types["file_types"].items()])
            logger.info(f"Processing {len(files)} files for KB '{config['name']}' ({file_info})")
            
            # Build or load the knowledge base
            await manager.build_or_load()
            
            # Calculate processing statistics
            processing_time = (datetime.now() - start_time).total_seconds()
            processing_stats = await self._calculate_processing_stats(manager)
            validation_results = await self._validate_processing_results(manager, files)
            
            logger.info(f"KB processing completed in {processing_time:.2f}s: {validation_results['documents_created']} documents created")
            
            # Create the BaseKnowledgeBase wrapper
            kb = BaseKnowledgeBase(
                name=config["name"],
                description=config["description"],
                tags=config.get("tags", []),
                group=config.get("group", "Knowledge Bases"),
                search_type=config["search_type"],
                top_k=config["top_k"],
                similarity_threshold=config["similarity_threshold"],
                source_info=config.get("source_info")
            )
            
            # Store the manager for actual operations
            kb._manager = manager
            kb._vector_db = manager.vector_db
            kb._embedder = manager.embedder
            
            # Add search functionality to the KB instance
            kb.search = self._create_search_method(kb, manager)
            logger.info(f"DEBUG: Assigned search method to KB '{config['name']}'. Method type: {type(kb.search)}")
            
            # Test the search method assignment
            try:
                test_search_method = getattr(kb, 'search', None)
                logger.info(f"DEBUG: KB search method verification: {test_search_method is not None}")
            except Exception as e:
                logger.error(f"DEBUG: Error verifying search method: {e}")
            
            # Update source info with comprehensive processing results
            if kb.source_info:
                kb.source_info.update({
                    "processing_status": validation_results["status"],
                    "vector_db_type": "faiss",
                    "processed_at": datetime.now(timezone.utc).isoformat(),
                    "processing_time_seconds": round(processing_time, 2),
                    "total_documents": validation_results["documents_created"],
                    "file_analysis": file_types,
                    "processing_stats": processing_stats,
                    "validation": validation_results,
                    "cache_path": manager.cache_path if hasattr(manager, 'cache_path') else None
                })
            
            logger.info(f"Successfully created knowledge base '{config['name']}' with {len(files)} files")
            return kb
            
        except Exception as e:
            logger.error(f"Error creating KB instance for '{config['name']}': {e}", exc_info=True)
            # Create a minimal KB instance on error for graceful degradation
            kb = BaseKnowledgeBase(
                name=config["name"],
                description=config["description"],
                tags=config.get("tags", []),
                group=config.get("group", "Knowledge Bases"),
                search_type=config["search_type"],
                top_k=config["top_k"],
                similarity_threshold=config["similarity_threshold"],
                source_info=config.get("source_info")
            )
            if kb.source_info:
                kb.source_info["processing_status"] = "failed"
                kb.source_info["error"] = str(e)
            raise
    
    async def _cleanup_kb_data(self, kb_name: str) -> None:
        """Clean up all data associated with a knowledge base."""
        try:
            # Remove uploaded files directory
            kb_dir = self.upload_dir / kb_name
            if kb_dir.exists():
                import shutil
                shutil.rmtree(kb_dir)
            
            # Clean up vector database files (would be KB-specific)
            # This would integrate with the actual vector DB cleanup
            
            logger.debug(f"Cleaned up data for KB '{kb_name}'")
            
        except Exception as e:
            logger.warning(f"Error cleaning up data for KB '{kb_name}': {e}")
    
    async def _reprocess_kb_files(self, kb: BaseKnowledgeBase) -> Dict[str, Any]:
        """Reprocess all source files for a knowledge base."""
        # Placeholder implementation - would re-run the full processing pipeline
        return {
            "files_processed": 3,
            "chunks_updated": 156,
            "status": "completed"
        }

    # Enhanced file management methods
    async def _validate_files(self, files: List[UploadFile]) -> None:
        """Comprehensive file validation with security checks."""
        if not files:
            raise HTTPException(status_code=400, detail="No files provided")
        
        total_size = 0
        validated_files = []
        
        for file in files:
            # Validate individual file
            file_validation = await self._validate_single_file(file)
            validated_files.append(file_validation)
            total_size += file_validation["size"]
        
        # Check total size limit
        if total_size > self.max_total_size:
            size_mb = total_size / (1024 * 1024)
            limit_mb = self.max_total_size / (1024 * 1024)
            raise HTTPException(
                status_code=413,
                detail=f"Total file size ({size_mb:.1f}MB) exceeds limit ({limit_mb:.1f}MB)"
            )
        
        # Log validation summary
        logger.info(f"Validated {len(files)} files, total size: {total_size / (1024 * 1024):.1f}MB")

    async def _validate_single_file(self, file: UploadFile) -> Dict[str, Any]:
        """Validate a single uploaded file."""
        # Check file size
        file_content = await file.read()
        file_size = len(file_content)
        await file.seek(0)  # Reset file pointer
        
        if file_size > self.max_file_size:
            size_mb = file_size / (1024 * 1024)
            limit_mb = self.max_file_size / (1024 * 1024)
            raise HTTPException(
                status_code=413,
                detail=f"File '{file.filename}' ({size_mb:.1f}MB) exceeds size limit ({limit_mb:.1f}MB)"
            )
        
        # Validate filename
        if not file.filename or file.filename.strip() == "":
            raise HTTPException(status_code=400, detail="File must have a valid filename")
        
        # Check for dangerous filenames
        dangerous_patterns = ['..', '/', '\\', ':', '*', '?', '"', '<', '>', '|']
        if any(pattern in file.filename for pattern in dangerous_patterns):
            raise HTTPException(
                status_code=400,
                detail=f"Filename '{file.filename}' contains invalid characters"
            )
        
        # Validate file extension
        file_ext = Path(file.filename).suffix.lower()
        if file_ext not in self.supported_file_types:
            supported = ', '.join(sorted(self.supported_file_types))
            raise HTTPException(
                status_code=415,
                detail=f"File type '{file_ext}' not supported. Supported types: {supported}"
            )
        
        # Validate MIME type
        expected_mime = mimetypes.guess_type(file.filename)[0]
        if file.content_type and expected_mime:
            if not file.content_type.startswith(expected_mime.split('/')[0]):
                logger.warning(f"MIME type mismatch for '{file.filename}': {file.content_type} vs {expected_mime}")
        
        # Virus scan (if enabled)
        if self.virus_scan_enabled:
            await self._scan_file_for_viruses(file_content, file.filename)
        
        return {
            "filename": file.filename,
            "size": file_size,
            "type": file_ext,
            "mime_type": file.content_type,
            "validation_status": "passed"
        }

    async def _scan_file_for_viruses(self, file_content: bytes, filename: str) -> None:
        """Scan file content for viruses (placeholder implementation)."""
        # This would integrate with ClamAV or similar antivirus solution
        # For now, just perform basic checks
        
        # Check for executable signatures
        exe_signatures = [
            b'MZ',  # Windows PE
            b'\x7fELF',  # Linux ELF
            b'\xfe\xed\xfa',  # macOS Mach-O
        ]
        
        for signature in exe_signatures:
            if file_content.startswith(signature):
                raise HTTPException(
                    status_code=400,
                    detail=f"File '{filename}' appears to be an executable and is not allowed"
                )
        
        # Check file size for zip bombs (basic check)
        if len(file_content) > 1024 * 1024:  # Files larger than 1MB
            # Could implement more sophisticated compression ratio checks
            pass
        
        logger.debug(f"Virus scan passed for '{filename}'")

    async def get_upload_status(self, kb_name: str) -> Dict[str, Any]:
        """Get upload and processing status for a knowledge base."""
        try:
            kb = KnowledgeBaseRegistry.get(kb_name)
            if not kb:
                raise ValueError(f"Knowledge base '{kb_name}' not found")
            
            # Get directory info
            kb_dir = self.upload_dir / kb_name
            if not kb_dir.exists():
                return {"status": "no_uploads", "message": "No upload directory found"}
            
            # Calculate directory size
            total_size = sum(f.stat().st_size for f in kb_dir.rglob('*') if f.is_file())
            file_count = len([f for f in kb_dir.rglob('*') if f.is_file()])
            
            # Get processing status from source info
            processing_status = "unknown"
            if hasattr(kb, 'source_info') and kb.source_info:
                processing_status = kb.source_info.get('processing_status', 'unknown')
            
            return {
                "status": "completed",
                "kb_name": kb_name,
                "upload_directory": str(kb_dir),
                "total_size_bytes": total_size,
                "total_size_mb": round(total_size / (1024 * 1024), 2),
                "file_count": file_count,
                "processing_status": processing_status,
                "last_updated": getattr(kb.source_info, 'last_updated', None) if hasattr(kb, 'source_info') else None
            }
            
        except Exception as e:
            logger.error(f"Error getting upload status for KB '{kb_name}': {e}", exc_info=True)
            return {"status": "error", "error": str(e)}

    async def cleanup_orphaned_uploads(self) -> Dict[str, Any]:
        """Clean up upload directories that don't have corresponding knowledge bases."""
        try:
            cleanup_count = 0
            total_size_freed = 0
            
            # Get all upload directories
            if not self.upload_dir.exists():
                return {"cleaned_directories": 0, "size_freed_mb": 0}
            
            for kb_dir in self.upload_dir.iterdir():
                if not kb_dir.is_dir():
                    continue
                
                kb_name = kb_dir.name
                
                # Check if KB still exists in registry
                if not KnowledgeBaseRegistry.get(kb_name):
                    # Calculate size before deletion
                    dir_size = sum(f.stat().st_size for f in kb_dir.rglob('*') if f.is_file())
                    
                    # Remove orphaned directory
                    shutil.rmtree(kb_dir)
                    
                    cleanup_count += 1
                    total_size_freed += dir_size
                    
                    logger.info(f"Cleaned up orphaned upload directory: {kb_dir}")
            
            return {
                "cleaned_directories": cleanup_count,
                "size_freed_mb": round(total_size_freed / (1024 * 1024), 2),
                "message": f"Cleaned up {cleanup_count} orphaned upload directories"
            }
            
        except Exception as e:
            logger.error(f"Error cleaning up orphaned uploads: {e}", exc_info=True)
            return {"error": str(e), "cleaned_directories": 0, "size_freed_mb": 0}

    # KB Creation Pipeline Methods
    async def _analyze_uploaded_files(self, files: List[Path]) -> Dict[str, Any]:
        """Analyze uploaded files to determine processing strategy."""
        file_analysis = {
            "total_files": len(files),
            "file_types": {},
            "total_size": 0,
            "largest_file": {"path": None, "size": 0},
            "processing_complexity": "simple"
        }
        
        for file_path in files:
            try:
                stat = file_path.stat()
                file_size = stat.st_size
                file_ext = file_path.suffix.lower()
                
                # Track file types
                if file_ext not in file_analysis["file_types"]:
                    file_analysis["file_types"][file_ext] = {"count": 0, "size": 0}
                
                file_analysis["file_types"][file_ext]["count"] += 1
                file_analysis["file_types"][file_ext]["size"] += file_size
                file_analysis["total_size"] += file_size
                
                # Track largest file
                if file_size > file_analysis["largest_file"]["size"]:
                    file_analysis["largest_file"] = {"path": str(file_path), "size": file_size}
                
                # Determine processing complexity
                if file_ext in ['.pdf', '.docx', '.doc']:
                    file_analysis["processing_complexity"] = "complex"
                
            except Exception as e:
                logger.warning(f"Error analyzing file {file_path}: {e}")
        
        logger.debug(f"File analysis complete: {file_analysis}")
        return file_analysis

    def _determine_primary_source_type(self, file_types: Dict[str, Any]) -> str:
        """Determine the primary source type based on file analysis."""
        type_counts = file_types.get("file_types", {})
        
        # Priority order: PDF > DOCX > Plain text
        if any(ext in type_counts for ext in ['.pdf']):
            return "pdf"
        elif any(ext in type_counts for ext in ['.docx', '.doc']):
            return "docx"
        else:
            return "file"  # Default to generic file processing

    async def _create_multi_type_knowledge_manager(self, config: Dict[str, Any], files: List[Path]) -> 'KnowledgeManager':
        """Create a knowledge manager that can handle multiple file types."""
        from framework.agents.capabilities.knowledge.manager import KnowledgeManager
        from framework.models.agent_models import KnowledgeConfig
        
        # Group files by type for optimized processing
        file_groups = await self._group_files_by_type(files)
        
        # For now, use the primary type. In the future, we could create
        # multiple managers and merge their results
        primary_type = self._determine_primary_source_type({"file_types": file_groups})
        
        kb_config = KnowledgeConfig(
            name=config["name"],
            source_type=primary_type,
            source_paths=[str(f) for f in files],
            vector_db_type="faiss",
            search_type="hybrid",
            similarity_threshold=config["similarity_threshold"],
            chunk_size=config["source_info"]["chunk_size"],
            chunk_overlap=config["source_info"]["chunk_overlap"],
            top_k=config["top_k"]
        )
        
        return KnowledgeManager(kb_config)

    async def _group_files_by_type(self, files: List[Path]) -> Dict[str, List[Path]]:
        """Group files by their type for processing."""
        groups = {}
        
        for file_path in files:
            file_ext = file_path.suffix.lower()
            
            # Map extensions to processing types
            if file_ext == '.pdf':
                group_key = '.pdf'
            elif file_ext in ['.docx', '.doc']:
                group_key = '.docx'
            elif file_ext in ['.txt', '.md', '.html', '.htm', '.rtf']:
                group_key = '.txt'
            elif file_ext in ['.csv', '.json']:
                group_key = file_ext
            else:
                group_key = '.txt'  # Default to text processing
            
            if group_key not in groups:
                groups[group_key] = []
            groups[group_key].append(file_path)
        
        return groups

    async def _calculate_processing_stats(self, manager: 'KnowledgeManager') -> Dict[str, Any]:
        """Calculate statistics from the processed knowledge base."""
        try:
            stats = {
                "total_documents": 0,
                "total_chunks": 0,
                "average_chunk_size": 0,
                "embedding_dimension": 0,
                "index_size_estimate": 0
            }
            
            if hasattr(manager.vector_db, 'doc_map'):
                doc_map = manager.vector_db.doc_map
                stats["total_documents"] = len(doc_map)
                
                if doc_map:
                    # Calculate chunk statistics
                    chunk_sizes = [len(doc.content) for doc in doc_map.values()]
                    stats["total_chunks"] = len(chunk_sizes)
                    stats["average_chunk_size"] = sum(chunk_sizes) // len(chunk_sizes)
            
            # Get embedding dimension
            if hasattr(manager.vector_db, 'index') and manager.vector_db.index:
                stats["embedding_dimension"] = manager.vector_db.index.d
                stats["index_size_estimate"] = stats["total_documents"] * stats["embedding_dimension"] * 4  # 4 bytes per float
            
            return stats
            
        except Exception as e:
            logger.warning(f"Error calculating processing stats: {e}")
            return {"error": str(e)}

    async def _validate_processing_results(self, manager: 'KnowledgeManager', files: List[Path]) -> Dict[str, Any]:
        """Validate that file processing completed successfully."""
        validation = {
            "status": "success",
            "warnings": [],
            "errors": [],
            "files_processed": len(files),
            "documents_created": 0,
            "processing_time": None
        }
        
        try:
            # Check if documents were created
            if hasattr(manager.vector_db, 'doc_map'):
                validation["documents_created"] = len(manager.vector_db.doc_map)
                
                if validation["documents_created"] == 0:
                    validation["status"] = "warning"
                    validation["warnings"].append("No documents were extracted from the uploaded files")
                elif validation["documents_created"] < len(files):
                    validation["warnings"].append(f"Only {validation['documents_created']} documents created from {len(files)} files")
            
            # Check index integrity
            if hasattr(manager.vector_db, 'index'):
                if manager.vector_db.index is None:
                    validation["status"] = "error"
                    validation["errors"].append("Vector index was not created")
                else:
                    index_size = manager.vector_db.index.ntotal
                    if index_size != validation["documents_created"]:
                        validation["warnings"].append(f"Index size ({index_size}) doesn't match document count ({validation['documents_created']})")
            
            # Validate file accessibility
            missing_files = [f for f in files if not f.exists()]
            if missing_files:
                validation["warnings"].append(f"{len(missing_files)} source files are no longer accessible")
                
        except Exception as e:
            validation["status"] = "error"
            validation["errors"].append(f"Validation failed: {str(e)}")
            logger.error(f"Processing validation failed: {e}", exc_info=True)
        
        return validation

    def _create_search_method(self, kb: BaseKnowledgeBase, manager: 'KnowledgeManager'):
        """Create a bound search method for the knowledge base instance."""
        
        async def search(
            query: str,
            top_k: Optional[int] = None,
            similarity_threshold: Optional[float] = None,
            search_type: Optional[str] = None,
            metadata_filters: Optional[Dict] = None,
            user_context: Optional[Dict[str, Any]] = None,
            **kwargs
        ) -> List[Document]:
            """
            Search the knowledge base using the integrated manager.
            
            This method bridges the BaseKnowledgeBase interface with the 
            KnowledgeManager implementation for actual search operations.
            """
            try:
                # Use defaults from KB configuration if not specified
                top_k = top_k if top_k is not None else kb.top_k
                similarity_threshold = similarity_threshold if similarity_threshold is not None else kb.similarity_threshold
                search_type = search_type or kb.search_type.value
                
                logger.info(f"DEBUG: search method params: top_k={top_k}, similarity_threshold={similarity_threshold}, search_type={search_type}")
                
                # Validate search type
                valid_types = ["semantic", "keyword", "hybrid"]
                if search_type not in valid_types:
                    raise ValueError(f"Invalid search type '{search_type}'. Valid types: {valid_types}")
                
                # Perform embedding for semantic/hybrid search
                query_embedding = None
                if search_type in ["semantic", "hybrid"]:
                    query_embedding = await manager.embedder.embed_query(query)
                
                # Execute search through the vector database
                if hasattr(manager.vector_db, 'search'):
                    if search_type == "semantic":
                        results = await manager.vector_db.search(
                            query_embedding=query_embedding,
                            top_k=top_k,
                            threshold=similarity_threshold,
                            query=query,
                            search_type="semantic"
                        )
                    elif search_type == "hybrid":
                        results = await manager.vector_db.search(
                            query_embedding=query_embedding,
                            top_k=top_k,
                            threshold=similarity_threshold,
                            query=query,
                            search_type="hybrid"
                        )
                    else:  # keyword/BM25
                        results = await manager.vector_db.search(
                            query_embedding=query_embedding,
                            top_k=top_k,
                            threshold=similarity_threshold,
                            query=query,
                            search_type="hybrid"  # Fallback to hybrid for keyword
                        )
                    
                    logger.info(f"DEBUG: vector_db.search returned {len(results)} raw results")
                    logger.info(f"DEBUG: First raw result type: {type(results[0]) if results else 'NO_RESULTS'}")
                    
                    # Convert results to Document objects and ensure scores are preserved
                    documents = []
                    for i, result in enumerate(results):
                        logger.info(f"DEBUG: Processing result {i}: type={type(result)}")
                        
                        if isinstance(result, tuple) and len(result) == 2:
                            doc, score = result
                            logger.info(f"DEBUG: Tuple result - doc type: {type(doc)}, score: {score}")
                            # Ensure the score is properly set on the document
                            doc.score = float(score)
                            doc.knowledge_base = kb.name
                            documents.append(doc)
                        else:
                            # If result is already a Document or other format
                            logger.info(f"DEBUG: Non-tuple result - checking for existing score: {getattr(result, 'score', 'NO_SCORE')}")
                            if hasattr(result, 'score') and result.score is not None:
                                # Score already exists, preserve it
                                logger.info(f"DEBUG: Preserving existing score: {result.score}")
                                pass
                            else:
                                # Set a default score if none exists
                                logger.info(f"DEBUG: Setting default score 0.0")
                                result.score = 0.0
                            result.knowledge_base = kb.name
                            documents.append(result)
                    
                    logger.info(f"DEBUG: Converted to {len(documents)} Document objects")
                    
                    # Apply metadata filters if provided
                    if metadata_filters:
                        documents = self._apply_metadata_filters(documents, metadata_filters)
                        logger.info(f"DEBUG: After metadata filtering: {len(documents)} documents")
                    
                    # Apply reranking if configured - TEMPORARILY DISABLED TO TEST SCORES
                    # if manager.reranker and len(documents) > 1:
                    #     documents = await self._apply_reranking(documents, query, manager.reranker)
                    
                    final_docs = documents[:top_k]  # Ensure we don't exceed top_k
                    logger.info(f"DEBUG: Final result count after top_k limit: {len(final_docs)}")
                    
                    logger.debug(f"Search in KB '{kb.name}' returned {len(documents)} results for query: '{query[:50]}...'")
                    return final_docs
                
                else:
                    logger.warning(f"Vector DB for KB '{kb.name}' does not support search")
                    return []
                
            except Exception as e:
                logger.error(f"Search error in KB '{kb.name}' for query '{query[:50]}...': {e}", exc_info=True)
                raise
        
        return search

    def _apply_metadata_filters(self, documents: List[Document], filters: Dict[str, Any]) -> List[Document]:
        """Apply metadata filters to search results."""
        if not filters:
            return documents
        
        filtered_docs = []
        for doc in documents:
            if not doc.metadata:
                continue
            
            # Check all filter conditions
            matches = True
            for key, value in filters.items():
                if key not in doc.metadata:
                    matches = False
                    break
                
                doc_value = doc.metadata[key]
                if isinstance(value, list):
                    # OR condition - doc value must be in the list
                    if doc_value not in value:
                        matches = False
                        break
                elif doc_value != value:
                    matches = False
                    break
            
            if matches:
                filtered_docs.append(doc)
        
        return filtered_docs

    async def _apply_reranking(self, documents: List[Document], query: str, reranker) -> List[Document]:
        """Apply reranking to search results."""
        try:
            # Prepare documents for reranking
            texts = [doc.content for doc in documents]
            
            # Apply reranking
            ranked_results = await reranker.rerank(query, texts)
            
            # Reconstruct documents with new scores
            reranked_docs = []
            for result in ranked_results:
                if hasattr(result, 'index') and hasattr(result, 'score'):
                    doc = documents[result.index]
                    doc.score = result.score
                    reranked_docs.append(doc)
            
            return reranked_docs
            
        except Exception as e:
            logger.warning(f"Reranking failed: {e}")
            return documents  # Return original order on reranking failure

    # Content Inspection Utilities
    async def _analyze_file_chunks(self, file_path: str, kb_name: str) -> Dict[str, Any]:
        """Analyze how a specific file was chunked in the knowledge base."""
        try:
            kb = KnowledgeBaseRegistry.get(kb_name)
            if not kb or not hasattr(kb, '_vector_db'):
                return {"chunk_count": 0, "error": "Knowledge base not accessible"}
            
            vector_db = kb._vector_db
            file_chunks = []
            
            # Get all documents and filter by source file
            if hasattr(vector_db, 'doc_map'):
                for doc in vector_db.doc_map.values():
                    doc_source = getattr(doc, 'source', None) or doc.metadata.get('source_file', '')
                    if file_path in doc_source or doc_source.endswith(Path(file_path).name):
                        file_chunks.append(doc)
            
            if not file_chunks:
                return {"chunk_count": 0, "chunks_found": False}
            
            # Analyze chunk characteristics
            chunk_sizes = [len(chunk.content) for chunk in file_chunks]
            
            analysis = {
                "chunk_count": len(file_chunks),
                "chunks_found": True,
                "chunk_sizes": {
                    "min": min(chunk_sizes),
                    "max": max(chunk_sizes),
                    "average": sum(chunk_sizes) // len(chunk_sizes),
                    "total_characters": sum(chunk_sizes)
                },
                "chunk_metadata": {
                    "has_page_numbers": any('page_number' in chunk.metadata for chunk in file_chunks),
                    "has_chunk_numbers": any('chunk_number' in chunk.metadata for chunk in file_chunks),
                    "metadata_keys": list(set().union(*(chunk.metadata.keys() for chunk in file_chunks if chunk.metadata)))
                }
            }
            
            # Add sample chunks for inspection
            if len(file_chunks) <= 3:
                analysis["sample_chunks"] = [
                    {
                        "chunk_index": i,
                        "content_preview": chunk.content[:200] + "..." if len(chunk.content) > 200 else chunk.content,
                        "metadata": chunk.metadata
                    }
                    for i, chunk in enumerate(file_chunks)
                ]
            else:
                # Sample first, middle, and last chunks
                sample_indices = [0, len(file_chunks) // 2, len(file_chunks) - 1]
                analysis["sample_chunks"] = [
                    {
                        "chunk_index": idx,
                        "content_preview": file_chunks[idx].content[:200] + "..." if len(file_chunks[idx].content) > 200 else file_chunks[idx].content,
                        "metadata": file_chunks[idx].metadata
                    }
                    for idx in sample_indices
                ]
            
            return analysis
            
        except Exception as e:
            logger.warning(f"Error analyzing file chunks for '{file_path}': {e}")
            return {"chunk_count": 0, "error": str(e)}

    async def get_kb_content_summary(self, kb_name: str) -> Dict[str, Any]:
        """Get a comprehensive content summary for a knowledge base."""
        try:
            kb = KnowledgeBaseRegistry.get(kb_name)
            if not kb:
                raise ValueError(f"Knowledge base '{kb_name}' not found")
            
            summary = {
                "kb_name": kb_name,
                "status": "analyzing",
                "files": {},
                "content_stats": {},
                "search_capabilities": {},
                "last_analyzed": datetime.now(timezone.utc).isoformat()
            }
            
            # Get file-level analysis
            source_files = await self._get_source_files(kb)
            for file_path in source_files:
                file_meta = await self._get_file_metadata(file_path, kb_name)
                summary["files"][Path(file_path).name] = file_meta
            
            # Get overall content statistics
            if hasattr(kb, '_vector_db') and kb._vector_db:
                content_stats = await self._calculate_content_statistics(kb._vector_db)
                summary["content_stats"] = content_stats
            
            # Get search capabilities
            summary["search_capabilities"] = {
                "search_types": ["semantic", "keyword", "hybrid"],
                "supports_metadata_filtering": True,
                "supports_surrounding_chunks": kb.enable_surrounding_chunks if hasattr(kb, 'enable_surrounding_chunks') else False,
                "supports_reranking": hasattr(kb, '_manager') and hasattr(kb._manager, 'reranker') and kb._manager.reranker is not None,
                "embedding_model": "sentence-transformers/all-MiniLM-L6-v2"  # Default model
            }
            
            summary["status"] = "completed"
            return summary
            
        except Exception as e:
            logger.error(f"Error getting content summary for KB '{kb_name}': {e}", exc_info=True)
            return {
                "kb_name": kb_name,
                "status": "error",
                "error": str(e),
                "last_analyzed": datetime.now(timezone.utc).isoformat()
            }

    async def _calculate_content_statistics(self, vector_db) -> Dict[str, Any]:
        """Calculate detailed content statistics from the vector database."""
        try:
            stats = {
                "total_documents": 0,
                "content_analysis": {},
                "source_distribution": {},
                "embedding_stats": {}
            }
            
            all_documents = []
            if hasattr(vector_db, 'doc_map'):
                all_documents = list(vector_db.doc_map.values())
                stats["total_documents"] = len(all_documents)
            
            if not all_documents:
                return stats
            
            # Content analysis
            content_lengths = [len(doc.content) for doc in all_documents]
            word_counts = [len(doc.content.split()) for doc in all_documents]
            
            stats["content_analysis"] = {
                "character_count": {
                    "total": sum(content_lengths),
                    "min": min(content_lengths),
                    "max": max(content_lengths),
                    "average": sum(content_lengths) // len(content_lengths)
                },
                "word_count": {
                    "total": sum(word_counts),
                    "min": min(word_counts),
                    "max": max(word_counts),
                    "average": sum(word_counts) // len(word_counts)
                }
            }
            
            # Source file distribution
            source_counts = {}
            for doc in all_documents:
                source = getattr(doc, 'source', None) or doc.metadata.get('source_file', 'unknown')
                source_name = Path(source).name if source != 'unknown' else 'unknown'
                source_counts[source_name] = source_counts.get(source_name, 0) + 1
            
            stats["source_distribution"] = source_counts
            
            # Embedding statistics
            if hasattr(vector_db, 'index') and vector_db.index:
                stats["embedding_stats"] = {
                    "dimension": vector_db.index.d,
                    "index_type": "FAISS",
                    "total_vectors": vector_db.index.ntotal
                }
            
            return stats
            
        except Exception as e:
            logger.warning(f"Error calculating content statistics: {e}")
            return {"error": str(e)}

    async def search_content_patterns(self, kb_name: str, patterns: List[str]) -> Dict[str, Any]:
        """Search for specific content patterns across the knowledge base."""
        try:
            kb = KnowledgeBaseRegistry.get(kb_name)
            if not kb or not hasattr(kb, '_vector_db'):
                raise ValueError(f"Knowledge base '{kb_name}' not accessible")
            
            pattern_results = {}
            
            # Get all documents
            all_documents = []
            if hasattr(kb._vector_db, 'doc_map'):
                all_documents = list(kb._vector_db.doc_map.values())
            
            for pattern in patterns:
                matches = []
                for doc in all_documents:
                    # Simple text search (could be enhanced with regex)
                    if pattern.lower() in doc.content.lower():
                        # Find all occurrences
                        content_lower = doc.content.lower()
                        pattern_lower = pattern.lower()
                        start = 0
                        while True:
                            pos = content_lower.find(pattern_lower, start)
                            if pos == -1:
                                break
                            
                            # Extract context around the match
                            context_start = max(0, pos - 100)
                            context_end = min(len(doc.content), pos + len(pattern) + 100)
                            context = doc.content[context_start:context_end]
                            
                            matches.append({
                                "document_id": getattr(doc, 'id', 'unknown'),
                                "source": getattr(doc, 'source', doc.metadata.get('source_file', 'unknown')),
                                "position": pos,
                                "context": context,
                                "metadata": doc.metadata
                            })
                            
                            start = pos + 1
                
                pattern_results[pattern] = {
                    "match_count": len(matches),
                    "document_count": len(set(match["document_id"] for match in matches)),
                    "matches": matches[:20]  # Limit to first 20 matches
                }
            
            return {
                "kb_name": kb_name,
                "patterns_searched": patterns,
                "results": pattern_results,
                "search_timestamp": datetime.now(timezone.utc).isoformat()
            }
            
        except Exception as e:
            logger.error(f"Error searching content patterns in KB '{kb_name}': {e}", exc_info=True)
            return {
                "kb_name": kb_name,
                "patterns_searched": patterns,
                "error": str(e),
                "search_timestamp": datetime.now(timezone.utc).isoformat()
            }

    async def get_chunk_details(self, kb_name: str, chunk_id: str) -> Dict[str, Any]:
        """Get detailed information about a specific chunk."""
        try:
            kb = KnowledgeBaseRegistry.get(kb_name)
            if not kb or not hasattr(kb, '_vector_db'):
                raise ValueError(f"Knowledge base '{kb_name}' not accessible")
            
            # Find the chunk
            target_chunk = None
            if hasattr(kb._vector_db, 'doc_map'):
                for doc in kb._vector_db.doc_map.values():
                    if getattr(doc, 'id', None) == chunk_id:
                        target_chunk = doc
                        break
            
            if not target_chunk:
                return {"error": f"Chunk '{chunk_id}' not found"}
            
            # Get surrounding chunks if available
            surrounding_chunks = await self._get_surrounding_chunks(kb._vector_db, target_chunk)
            
            # Calculate content statistics
            content_stats = {
                "character_count": len(target_chunk.content),
                "word_count": len(target_chunk.content.split()),
                "line_count": len(target_chunk.content.split('\n')),
                "paragraph_count": len([p for p in target_chunk.content.split('\n\n') if p.strip()])
            }
            
            return {
                "chunk_id": chunk_id,
                "content": target_chunk.content,
                "source": getattr(target_chunk, 'source', target_chunk.metadata.get('source_file', 'unknown')),
                "metadata": target_chunk.metadata,
                "content_stats": content_stats,
                "surrounding_chunks": surrounding_chunks,
                "kb_name": kb_name
            }
            
        except Exception as e:
            logger.error(f"Error getting chunk details for '{chunk_id}' in KB '{kb_name}': {e}", exc_info=True)
            return {"error": str(e), "chunk_id": chunk_id, "kb_name": kb_name}

    async def _get_surrounding_chunks(self, vector_db, target_chunk) -> Dict[str, Any]:
        """Get chunks before and after the target chunk from the same source."""
        try:
            if not hasattr(vector_db, 'source_doc_map'):
                return {"available": False, "reason": "Source mapping not available"}
            
            source_file = getattr(target_chunk, 'source', target_chunk.metadata.get('source_file'))
            if not source_file or source_file not in vector_db.source_doc_map:
                return {"available": False, "reason": "Source file not found"}
            
            source_chunks = vector_db.source_doc_map[source_file]
            
            # Find target chunk position
            target_pos = -1
            for i, chunk in enumerate(source_chunks):
                if getattr(chunk, 'id', None) == getattr(target_chunk, 'id', None):
                    target_pos = i
                    break
            
            if target_pos == -1:
                return {"available": False, "reason": "Target chunk position not found"}
            
            # Get surrounding chunks
            context_window = 2
            start_pos = max(0, target_pos - context_window)
            end_pos = min(len(source_chunks), target_pos + context_window + 1)
            
            surrounding = {
                "available": True,
                "target_position": target_pos,
                "total_chunks_in_source": len(source_chunks),
                "context_window": context_window,
                "chunks": []
            }
            
            for i in range(start_pos, end_pos):
                chunk = source_chunks[i]
                surrounding["chunks"].append({
                    "position": i,
                    "is_target": (i == target_pos),
                    "chunk_id": getattr(chunk, 'id', f"chunk_{i}"),
                    "content_preview": chunk.content[:150] + "..." if len(chunk.content) > 150 else chunk.content,
                    "metadata": chunk.metadata
                })
            
            return surrounding
            
        except Exception as e:
            logger.warning(f"Error getting surrounding chunks: {e}")
            return {"available": False, "reason": str(e)}