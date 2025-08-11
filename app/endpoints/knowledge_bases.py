"""Knowledge Base API Endpoints - Full CRUD Operations"""

from typing import List, Dict, Any, Optional
from fastapi import APIRouter, HTTPException, Query, Path, UploadFile, File, Form  # type: ignore
from pydantic import BaseModel  # type: ignore
from datetime import datetime, timezone
import os
import mimetypes
from pathlib import Path as PathLib

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.logging.enhanced_logger import get_logger
from framework.utils.file_utils import (
    get_file_metadata, validate_uploaded_files, save_uploaded_files, 
    determine_source_type, cleanup_kb_data, SUPPORTED_FILE_TYPES,
    MAX_FILE_SIZE, MAX_TOTAL_SIZE
)
from framework.services import ServiceRegistry

logger = get_logger()

# Create router for knowledge base endpoints  
router = APIRouter(prefix="/knowledge-bases", tags=["knowledge-bases"])

# Create a separate router for the knowledge document endpoint (for legacy compatibility)
doc_router = APIRouter(prefix="/knowledge", tags=["knowledge-documents"])


class FileInfo(BaseModel):
    """File information within a knowledge base."""
    filename: str
    filepath: str
    size_bytes: int
    size_mb: float
    file_type: str
    chunk_count: Optional[int] = None
    last_modified: str
    processing_status: str
    s3_status: str = "unknown"  # "uploaded", "local_only", "unknown"
    s3_key: Optional[str] = None


class SearchRequest(BaseModel):
    """
    Request for knowledge base search functionality.
    
    Parameter Interaction:
    - top_k: Maximum number of results to return (always applied)
    - similarity_threshold: Minimum similarity score for semantic results only
      * For 'semantic' search: filters results by similarity score
      * For 'keyword' search: ignored (BM25 uses different scoring)
      * For 'hybrid' search: only filters semantic results, not keyword results
    """
    query: str
    search_type: str = "semantic"  # "semantic", "keyword", or "hybrid" 
    top_k: int = 10  # Maximum number of results to return
    similarity_threshold: Optional[float] = None  # Min similarity for semantic results only
    # Advanced search features
    enable_query_rewrite: bool = False
    enable_query_expansion: bool = False
    enable_hyde: bool = False
    enable_surrounding_chunks: bool = False
    neighboring_chunks_count: int = 0
    # Filters
    metadata_filters: Optional[Dict] = None
    filters_sql: Optional[str] = None
    # Fusion and scoring knobs
    alpha: Optional[float] = None
    rrf_k: Optional[int] = None
    freshness_boost: Optional[bool] = None
    freshness_half_life_days: Optional[float] = None
    # Multi-vector blending
    title_alpha: Optional[float] = None
    field_alphas: Optional[Dict[str, float]] = None
    # Reranking
    rerank: Optional[bool] = None
    reranker_model: Optional[str] = None


class KnowledgeBaseRequest(BaseModel):
    """Request to update knowledge base configuration."""
    # KB Metadata
    description: Optional[str] = None
    tags: Optional[List[str]] = None
    group: Optional[str] = None
    # KB Search Defaults
    search_type: Optional[str] = None
    top_k: Optional[int] = None
    similarity_threshold: Optional[float] = None
    # KB Initialization Settings
    enable_query_rewrite: Optional[bool] = None
    enable_reranking: Optional[bool] = None


@router.get("")
async def list_knowledge_bases():
    """List all available knowledge bases with metadata."""
    try:
        all_kbs = KnowledgeBase.list()
        
        kb_info_list = []
        for kb in all_kbs:
            # Start with KB's to_dict() and add API-specific fields
            kb_info = kb.to_dict()
            kb_stats = kb.get_stats()
            
            # Find which agents are using this knowledge base
            agents_using = []
            agent_access = []
            try:
                from main import agent_registry
                for agent_id, agent in agent_registry.list_all():
                    # Check if agent has knowledge_bases attribute and the KB is in it
                    if hasattr(agent, 'knowledge_bases') and getattr(agent, 'knowledge_bases', None):
                        kb_list = getattr(agent, 'knowledge_bases', [])
                        if kb.name in kb_list:
                            agents_using.append(agent.name)
                            agent_access.append(agent.name)
            except Exception as e:
                logger.warning(f"Could not determine agent usage for KB '{kb.name}': {e}")
            
            # Add API-specific fields with frontend-expected structure
            kb_info.update({
                "id": kb.id,
                "file_count": len(kb.source_paths),
                "chunk_count": kb_stats.get("total_chunks", 0),
                "created_at": kb_stats.get("created_at", "2024-01-01T00:00:00Z"),
                "updated_at": kb_stats.get("updated_at", "2024-01-01T00:00:00Z"),
                # Core search configuration at top level
                "search_type": kb.search_type.value if hasattr(kb.search_type, 'value') else kb.search_type,
                "top_k": kb.top_k,
                "similarity_threshold": kb.similarity_threshold,
                # Agent usage information
                "agents_using": agents_using,
                "agent_access": agent_access,
                # Advanced feature flags for frontend
                "enable_reranking": kb.enable_reranking,
                "enable_query_rewrite": kb.enable_query_rewriting,
                "enable_query_expansion": True,  # Always available
                "enable_hyde": True,  # Always available
                "enable_surrounding_chunks": True  # Always available
            })
            
            # Remove legacy 'defaults' object - no longer needed
            if "defaults" in kb_info:
                del kb_info["defaults"]
            
            kb_info_list.append(kb_info)
        
        logger.info(f"Returning {len(kb_info_list)} knowledge bases")
        return kb_info_list
        
    except Exception as e:
        logger.error(f"Error listing knowledge bases: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error listing knowledge bases: {str(e)}")


@router.get("/{id}")
async def get_knowledge_base(id: str = Path(...)):
    """Get detailed information about a specific knowledge base."""
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
        
        # Start with KB's to_dict() and add API-specific fields
        kb_info = kb.to_dict()
        kb_stats = kb.get_stats()
        
        # Calculate file stats
        files_data = []
        total_size = 0
        for file_path in kb.source_paths:
            try:
                file_info = await get_file_metadata(file_path)
                files_data.append(file_info)
                total_size += file_info.get("size_bytes", 0)
            except Exception as e:
                logger.warning(f"Could not get file info for '{file_path}': {e}")
        
        total_chunks = kb_stats.get("total_chunks", 0)
        
        # Find which agents are using this knowledge base
        agents_using = []
        agent_access = []
        try:
            from main import agent_registry
            for agent_id, agent in agent_registry.list_all():
                # Check if agent has knowledge_bases attribute and the KB is in it
                if hasattr(agent, 'knowledge_bases') and getattr(agent, 'knowledge_bases', None):
                    kb_list = getattr(agent, 'knowledge_bases', [])
                    if kb.name in kb_list:
                        agents_using.append(agent.name)
                        agent_access.append(agent.name)
        except Exception as e:
            logger.warning(f"Could not determine agent usage for KB '{id}': {e}")
        
        # Add API-specific fields with frontend-expected structure
        kb_info.update({
            "id": kb.id,
            "file_count": len(files_data),
            "chunk_count": total_chunks,
            "created_at": kb_stats.get("created_at", "2024-01-01T00:00:00Z"),
            "updated_at": kb_stats.get("updated_at", "2024-01-01T00:00:00Z"),
            # Core search configuration at top level
            "search_type": kb.search_type.value if hasattr(kb.search_type, 'value') else kb.search_type,
            "top_k": kb.top_k,
            "similarity_threshold": kb.similarity_threshold,
            # Agent usage information
            "agents_using": agents_using,
            "agent_access": agent_access,
            # Processing stats
            "processing_stats": {
                "total_files": len(files_data),
                "total_chunks": total_chunks,
                "total_characters": total_size,
                "total_words": total_size // 5,  # Rough word count estimate
                "avg_chunk_size": kb_stats.get("avg_chunk_size", 500)
            },
            # Advanced feature flags for frontend
            "enable_reranking": kb.enable_reranking,
            "enable_query_rewrite": kb.enable_query_rewriting,
            "enable_query_expansion": True,  # Always available
            "enable_hyde": True,  # Always available
            "enable_surrounding_chunks": True  # Always available
        })
        
        # Remove legacy 'defaults' object - no longer needed
        if "defaults" in kb_info:
            del kb_info["defaults"]
        
        return kb_info
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting knowledge base '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error getting knowledge base: {str(e)}")


@router.get("/{id}/files", response_model=List[FileInfo])
async def list_kb_files(id: str = Path(...)):
    """List all source files in a knowledge base."""
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
        
        # Get file information directly from KB
        files_data = []
        for file_path in kb.source_paths:
            try:
                file_info = await get_file_metadata(file_path)
                
                # Check S3 status
                s3_status = "local_only"
                s3_key = None
                
                if ServiceRegistry.has('s3_service'):
                    try:
                        s3_service = ServiceRegistry.get('s3_service')
                        # Try to find corresponding S3 file
                        from pathlib import Path as PathLibPath
                        filename = PathLibPath(file_path).name
                        potential_s3_key = f"knowledge_bases/{kb.name}/{filename}"
                        
                        if await s3_service.file_exists(potential_s3_key):
                            s3_status = "uploaded"
                            s3_key = potential_s3_key
                    except Exception:
                        s3_status = "unknown"
                else:
                    s3_status = "s3_not_available"
                
                files_data.append(FileInfo(
                    filename=file_info["filename"],
                    filepath=file_info["filepath"],
                    size_bytes=file_info["size_bytes"],
                    size_mb=file_info["size_mb"],
                    file_type=file_info["file_type"],
                    chunk_count=file_info.get("chunk_count"),
                    last_modified=file_info["last_modified"],
                    processing_status=file_info.get("processing_status", "unknown"),
                    s3_status=s3_status,
                    s3_key=s3_key
                ))
            except Exception as e:
                logger.warning(f"Could not get file info for '{file_path}': {e}")

        logger.info(f"Returning {len(files_data)} files for knowledge base '{id}'")
        return files_data
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing files for KB '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error listing files: {str(e)}")


@router.get("/{id}/content")
async def browse_kb_content(
    id: str = Path(...),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    source_file: Optional[str] = Query(None)
):
    """Browse document chunks in a knowledge base with pagination."""
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
        
        # Ensure KB is initialized
        if not kb._initialized:
            await kb.initialize()
        
        # Get chunks using the vector DB directly
        try:
            # Access the vector DB directly to get all chunks
            if hasattr(kb, 'vector_db') and kb.vector_db and hasattr(kb.vector_db, 'doc_map'):
                # Get all documents from FAISS doc_map
                all_docs = [(doc, 1.0) for doc in kb.vector_db.doc_map.values()]
            else:
                # Fallback: try a very broad search
                all_docs = await kb.search(
                    query="document text content",  # Generic query that should match most content
                    top_k=10000,  # Large number to get all
                    similarity_threshold=0.0  # Very low threshold
                )
            
            # Handle the search results format (list of tuples)
            if all_docs and isinstance(all_docs[0], tuple):
                # Extract documents from (doc, score) tuples
                documents = [doc for doc, score in all_docs]
            else:
                # Direct list of documents
                documents = all_docs
            
            # Filter by source file if specified
            if source_file:
                filtered_docs = []
                for doc in documents:
                    doc_source = doc.metadata.get('source_file', '')
                    if source_file in doc_source or doc_source.endswith(source_file):
                        filtered_docs.append(doc)
                documents = filtered_docs
            
            # Sort for consistent pagination
            documents.sort(key=lambda d: (
                d.metadata.get('source_file', ''),
                d.metadata.get('chunk_number', 0)
            ))
            
            total_count = len(documents)
            
            # Apply pagination
            start_idx = (page - 1) * page_size
            end_idx = start_idx + page_size
            paginated_chunks = documents[start_idx:end_idx]
            
            content_result = {
                "chunks": [
                    {
                        "chunk_id": getattr(chunk, 'id', f"chunk_{i}"),
                        "content": chunk.content,
                        "source_file": chunk.metadata.get('source_file', 'unknown'),
                        "chunk_index": i,
                        "metadata": chunk.metadata
                    }
                    for i, chunk in enumerate(paginated_chunks)
                ],
                "pagination": {
                    "page": page,
                    "page_size": page_size,
                    "total_pages": (total_count + page_size - 1) // page_size,
                    "total_chunks": total_count,
                    "has_next": page < (total_count + page_size - 1) // page_size,
                    "has_previous": page > 1
                },
                "filter": {
                    "source_file": source_file
                }
            }
        except Exception as e:
            logger.error(f"Error browsing content for KB '{id}': {e}", exc_info=True)
            content_result = {
                "chunks": [],
                "pagination": {"page": page, "page_size": page_size, "total_pages": 0, "total_chunks": 0},
                "error": str(e)
            }
        logger.info(f"Returning page {page} of content for knowledge base '{id}'")
        return content_result
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error browsing content for KB '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error browsing content: {str(e)}")


@router.post("/{id}/search")
async def search_knowledge_base(
    search_request: SearchRequest,
    id: str = Path(...),
):
    """Search a knowledge base using the shared search logic for consistency."""
    try:
        # Import the shared search function from the retrieval tool
        from tools.internal.retrieval import search_knowledge_bases
        
        # Verify the knowledge base exists
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
        
        # Use the shared search function with kb_filter to search only this KB
        result = await search_knowledge_bases(
            query=search_request.query,
            top_k=search_request.top_k,
            search_type=search_request.search_type,
            similarity_threshold=search_request.similarity_threshold,
            enable_query_rewrite=search_request.enable_query_rewrite,
            enable_query_expansion=search_request.enable_query_expansion,
            enable_hyde=search_request.enable_hyde,
            enable_surrounding_chunks=search_request.enable_surrounding_chunks,
            neighboring_chunks_count=search_request.neighboring_chunks_count,
            metadata_filters=search_request.metadata_filters,
            filters_sql=search_request.filters_sql,
            # Fusion & freshness
            alpha=search_request.alpha,
            rrf_k=search_request.rrf_k,
            freshness_boost=search_request.freshness_boost,
            freshness_half_life_days=search_request.freshness_half_life_days,
            # Multi-vector blending
            title_alpha=search_request.title_alpha,
            field_alphas=search_request.field_alphas,
            # Reranking
            rerank=search_request.rerank,
            reranker_model=search_request.reranker_model,
            kb_filter=[kb.id],  # Use the KB's actual UUID instead of name
            agent_name=None
        )
        
        logger.info(f"Search completed for KB '{id}' with query: '{search_request.query[:50]}...' - {result['total_results']} results")
        
        return result
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error searching KB '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error searching knowledge base: {str(e)}")


@router.post("", status_code=201)
async def create_knowledge_base(
    files: List[UploadFile] = File(None),
    archive: Optional[UploadFile] = File(None),
    archive_bytes: Optional[bytes] = File(None),
    name: str = Form(...),
    description: str = Form(...),
    tags: str = Form(""),  # Comma-separated tags
    group: str = Form("Knowledge Bases"),
    search_type: str = Form("semantic"),
    top_k: int = Form(5),
    similarity_threshold: float = Form(0.7),
    chunk_size: int = Form(500),
    chunk_overlap: int = Form(50),
    # New optional parameters
    vector_db_type: str = Form("faiss"),
    user_metadata: Optional[str] = Form(None),  # JSON string applied to all files
    per_file_metadata: Optional[str] = Form(None),  # JSON mapping filename -> metadata dict
    enable_llm_enrichment: bool = Form(False),  # Generate summaries/descriptions via LLM
    # Multi-vector options
    enable_multi_vector: bool = Form(False),
    multi_vector_fields: Optional[str] = Form(None),  # JSON list of fields
    default_title_alpha: Optional[float] = Form(None),
):
    """Create a new knowledge base from uploaded files."""
    try:
        # Check if KB already exists
        if KnowledgeBase.get(name):
            raise HTTPException(status_code=400, detail=f"Knowledge base '{name}' already exists")
        
        # Collect all input files (regular uploads + optional archive unzip)
        all_files: List[UploadFile] = []
        if files:
            # Process any ZIPs uploaded via the 'files' field by extracting their contents
            from framework.utils.file_utils import save_temp_file
            import zipfile, tempfile, os as _os
            from starlette.datastructures import UploadFile as StarletteUploadFile
            for file_obj in files:
                try:
                    if (file_obj.filename or "").lower().endswith(".zip"):
                        zip_bytes = await file_obj.read()
                        if not zip_bytes:
                            continue
                        tmp_zip = await save_temp_file(zip_bytes, suffix=".zip", prefix=f"kb_{name}_")
                        extract_dir = tempfile.mkdtemp(prefix=f"kb_{name}_")
                        try:
                            with zipfile.ZipFile(tmp_zip, 'r') as zf:
                                zf.extractall(extract_dir)
                            for root, _, filenames in _os.walk(extract_dir):
                                for fn in filenames:
                                    full = _os.path.join(root, fn)
                                    ext = PathLib(full).suffix.lower()
                                    if ext not in SUPPORTED_FILE_TYPES:
                                        continue
                                    mime, _ = mimetypes.guess_type(full)
                                    f = StarletteUploadFile(filename=PathLib(full).name, file=open(full, 'rb'))
                                    # Best-effort content type
                                    try:
                                        f.content_type = mime or 'application/octet-stream'
                                    except Exception:
                                        pass
                                    all_files.append(f)  # type: ignore
                        except Exception as e:
                            logger.warning(f"Failed to process zip in files: {e}")
                    else:
                        # Non-zip file; include as-is
                        all_files.append(file_obj)
                except Exception as e:
                    logger.warning(f"Error handling uploaded file '{getattr(file_obj, 'filename', 'unknown')}': {e}")
        
        if archive is not None or archive_bytes is not None:
            # Save archive temporarily and unpack
            from framework.utils.file_utils import save_temp_file
            import zipfile, tempfile, os as _os
            # Read uploaded archive bytes and save to a temp file path
            # Robustly read archive bytes
            data_bytes = b""
            if archive_bytes:
                data_bytes = archive_bytes
            elif archive is not None:
                try:
                    data_bytes = await archive.read()
                except Exception:
                    data_bytes = b""
                if not data_bytes:
                    try:
                        await archive.seek(0)
                        data_bytes = await archive.read()
                    except Exception:
                        try:
                            # Fallback to sync file handle
                            archive.file.seek(0)
                            data_bytes = archive.file.read()
                        except Exception:
                            data_bytes = b""
            if data_bytes:
                tmp_path = await save_temp_file(data_bytes, suffix=".zip", prefix=f"kb_{name}_")
                extract_dir = tempfile.mkdtemp(prefix=f"kb_{name}_")
                try:
                    with zipfile.ZipFile(tmp_path, 'r') as zf:
                        zf.extractall(extract_dir)
                    # Walk extracted dir and build pseudo-UploadFile objects for supported files
                    from starlette.datastructures import UploadFile as StarletteUploadFile
                    for root, _, filenames in _os.walk(extract_dir):
                        for fn in filenames:
                            full = _os.path.join(root, fn)
                            # Only include supported types
                            ext = PathLib(full).suffix.lower()
                            if ext not in SUPPORTED_FILE_TYPES:
                                continue
                            # Wrap as UploadFile-like for our existing save pipeline
                            mime, _ = mimetypes.guess_type(full)
                            f = StarletteUploadFile(filename=PathLib(full).name, file=open(full, 'rb'))
                            try:
                                f.content_type = mime or 'application/octet-stream'
                            except Exception:
                                pass
                            all_files.append(f)  # type: ignore
                except Exception as e:
                    logger.warning(f"Failed to process archive: {e}")
        
        if not all_files:
            # If archive field was provided but produced no extracted files, treat as bad archive
            if archive is not None:
                raise HTTPException(status_code=400, detail="Invalid or empty archive provided")
            raise HTTPException(status_code=400, detail="No files provided. Upload files or an archive.")
        
        # Validate and save
        await validate_uploaded_files(all_files)
        saved_files = await save_uploaded_files(all_files, name)
        
        # Parse tags (comma-separated string to list)
        tags_list = [tag.strip() for tag in tags.split(",") if tag.strip()] if tags else []
        
        # Determine source type
        source_type = determine_source_type(saved_files)
        
        # Parse optional metadata JSON
        default_metadata: Optional[Dict[str, Any]] = None
        per_file_meta: Optional[Dict[str, Dict[str, Any]]] = None
        fields_list: Optional[List[str]] = None
        try:
            if user_metadata:
                import json
                default_metadata = json.loads(user_metadata)
            if per_file_metadata:
                import json
                per_file_meta = json.loads(per_file_metadata)
            if multi_vector_fields:
                import json
                fields_list = json.loads(multi_vector_fields)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid metadata or fields JSON: {e}")

        # Auto-generate KB description via LLM if not supplied and enrichment enabled
        if (not description or not description.strip()) and enable_llm_enrichment:
            try:
                from framework.services import ServiceRegistry
                from framework.llm.llm_service import LLMService
                llm_service = ServiceRegistry.get('llm_service', LLMService)
                file_list_preview = "\n".join([f"- {PathLib(p).name}" for p in saved_files[:20]])
                prompt = (
                    "You are summarizing a knowledge base composed of uploaded documents.\n"
                    "Write a concise 2-4 sentence description suitable for end-users.\n"
                    "Focus on what kinds of information the KB contains and typical use-cases.\n\n"
                    f"Files (sample):\n{file_list_preview}\n\n"
                    "Return only the description."
                )
                completion = await llm_service.create_chat_completion(
                    messages=[{"role": "user", "content": prompt}],
                    model="gpt-4o-mini",
                    temperature=0.2,
                    stream=False
                )
                if completion and hasattr(completion, 'choices') and completion.choices:
                    description = (completion.choices[0].message.content or "").strip()
            except Exception as e:
                logger.warning(f"Failed to auto-generate KB description: {e}")

        # Create KnowledgeBase directly
        kb = KnowledgeBase(
            name=name,
            description=description,
            source_paths=saved_files,
            tags=tags_list,
            group=group,
            source_type=source_type,
            search_type=search_type,
            top_k=top_k,
            similarity_threshold=similarity_threshold,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            vector_db_type=vector_db_type or "faiss",
            # New options
            default_metadata=default_metadata,
            per_file_metadata=per_file_meta,
            enable_llm_enrichment=enable_llm_enrichment,
            enable_multi_vector=enable_multi_vector,
            multi_vector_fields=fields_list or ["title", "section_title", "summary", "description"],
            default_title_alpha=default_title_alpha,
        )
        
        # Register and initialize
        await KnowledgeBase.register(kb, auto_initialize=True)
        
        logger.info(f"Created knowledge base '{name}' with {len(saved_files)} files")
        
        return {
            "message": f"Knowledge base '{name}' created successfully",
            "name": name,
            "files_uploaded": len(saved_files),
            "status": "completed",
            "configuration": kb.to_dict()
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating knowledge base '{name}': {e}", exc_info=True)
        # Clean up on error
        try:
            dir = PathLib("uploads/knowledge_bases") / name
            if dir.exists():
                import shutil
                shutil.rmtree(dir, ignore_errors=True)
        except (OSError, PermissionError) as cleanup_error:
            logger.warning(f"Failed to cleanup directory {dir}: {cleanup_error}")
        raise HTTPException(status_code=500, detail=f"Error creating knowledge base: {str(e)}")


@router.put("/{id}")
async def update_knowledge_base(
    request: KnowledgeBaseRequest,
    id: str = Path(...),
):
    """Update knowledge base configuration."""
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
        
        # Update KB directly
        updated_fields = []
        
        if request.description is not None:
            kb.description = request.description
            updated_fields.append("description")
            
        if request.tags is not None:
            kb.tags = request.tags
            updated_fields.append("tags")
            
        if request.group is not None:
            kb.group = request.group
            updated_fields.append("group")
            
        if request.search_type is not None:
            kb.search_type = kb._validate_search_type(request.search_type)
            updated_fields.append("search_type")
            
        if request.top_k is not None:
            kb.top_k = request.top_k
            updated_fields.append("top_k")
            
        if request.similarity_threshold is not None:
            kb.similarity_threshold = request.similarity_threshold
            updated_fields.append("similarity_threshold")
        
        # Update source info timestamp
        from datetime import datetime, timezone
        kb.source_info["last_updated"] = datetime.now(timezone.utc).isoformat()
        
        result = {
            "message": f"Knowledge base '{id}' updated successfully",
            "name": kb.name,
            "updated_fields": updated_fields,
            "configuration": kb.to_dict()
        }
        
        logger.info(f"Updated knowledge base '{id}': {', '.join(updated_fields)}")
        return result
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating knowledge base '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error updating knowledge base: {str(e)}")


@router.delete("/{id}")
async def delete_knowledge_base(
    id: str = Path(...),
):
    """Delete a knowledge base and all its data."""
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
        
        # Remove from registry by removing the KB from class storage
        if kb.id in KnowledgeBase._knowledge_bases:
            del KnowledgeBase._knowledge_bases[kb.id]
        if kb.name in KnowledgeBase._name_to_id:
            del KnowledgeBase._name_to_id[kb.name]
        
        # Clean up files and data
        await cleanup_kb_data(kb.name)
        
        logger.info(f"Deleted knowledge base '{id}'")
        return {"message": f"Knowledge base '{id}' deleted successfully"}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting knowledge base '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error deleting knowledge base: {str(e)}")


@router.post("/{id}/refresh")
async def refresh_knowledge_base(id: str = Path(...)):
    """Refresh knowledge base from source files."""
    try:
        # Get existing KB
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
        
        # Re-initialize the knowledge base (rebuild from sources)
        await kb.build_or_load()
        
        # Update timestamp
        from datetime import datetime, timezone
        kb.source_info["last_updated"] = datetime.now(timezone.utc).isoformat()
        
        # Get updated stats
        stats = kb.get_stats()
        
        result = {
            "message": f"Knowledge base '{id}' refresh completed",
            "name": kb.name,
            "files_processed": len(kb.source_paths),
            "chunks_updated": stats.get("total_chunks", 0),
            "status": "completed"
        }
        
        logger.info(f"Refreshed knowledge base '{id}'")
        return result
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error refreshing knowledge base '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error refreshing knowledge base: {str(e)}")


@router.get("/{id}/summary")
async def get_kb_content_summary(id: str = Path(...)):
    """Get a comprehensive content summary for a knowledge base."""
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
        
        # Get summary from KB stats and file info
        stats = kb.get_stats()
        files_data = []
        for file_path in kb.source_paths:
            try:
                file_info = await get_file_metadata(file_path)
                files_data.append(file_info)
            except Exception as e:
                logger.warning(f"Could not get file info for '{file_path}': {e}")
        
        summary = {
            "kb_name": id,
            "status": stats.get("status", "unknown"),
            "files": {file_data["filename"]: file_data for file_data in files_data},
            "content_stats": {
                "total_documents": stats.get("total_documents", 0),
                "total_chunks": stats.get("total_chunks", 0),
                "avg_chunk_size": stats.get("avg_chunk_size", 0),
                "index_size_mb": stats.get("index_size_mb", 0.0)
            },
            "search_capabilities": {
                "search_types": ["semantic", "keyword", "hybrid"],
                "supports_metadata_filtering": True,
                "supports_reranking": kb.enable_reranking,
                "supports_query_rewriting": kb.enable_query_rewriting
            },
            "last_analyzed": datetime.now(timezone.utc).isoformat()
        }
        
        logger.info(f"Generated content summary for knowledge base '{id}'")
        return summary
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting content summary for KB '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error getting content summary: {str(e)}")


@router.post("/{id}/patterns")
async def search_content_patterns(
    patterns: List[str],
    id: str = Path(...),
):
    """Search for specific content patterns across the knowledge base."""
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
        
        if not patterns:
            raise HTTPException(status_code=400, detail="At least one pattern must be provided")
        
        # Use the KB's search functionality for each pattern
        pattern_results = {}
        for pattern in patterns:
            try:
                results = await kb.search(pattern, top_k=20)  # Get more results for pattern matching
                pattern_results[pattern] = [
                    {
                        "content": doc.content,
                        "source": doc.metadata.get("source", "unknown"),
                        "score": doc.metadata.get("score", 0.0),
                        "chunk_id": doc.id
                    }
                    for doc in results
                ]
            except Exception as e:
                logger.warning(f"Error searching pattern '{pattern}': {e}")
                pattern_results[pattern] = []
        
        results = {
            "patterns": pattern_results,
            "total_patterns": len(patterns),
            "successful_searches": len([p for p in pattern_results.values() if p]),
            "search_timestamp": datetime.now(timezone.utc).isoformat()
        }
        
        logger.info(f"Searched {len(patterns)} patterns in knowledge base '{id}'")
        return results
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error searching patterns in KB '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error searching patterns: {str(e)}")


@router.get("/{id}/chunks/{chunk_id}")
async def get_chunk_details(
    id: str = Path(...),
    chunk_id: str = Path(...)
):
    """Get detailed information about a specific chunk."""
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
        
        # Try to find the chunk by searching for its ID or content
        try:
            # Search for the chunk ID in the knowledge base
            search_results = await kb.search(chunk_id, top_k=1)
            
            if search_results:
                doc = search_results[0]
                chunk_details = {
                    "chunk_id": chunk_id,
                    "kb_name": id,
                    "status": "found",
                    "content": doc.content,
                    "metadata": doc.metadata,
                    "source_file": doc.metadata.get("source", "unknown"),
                    "char_count": len(doc.content),
                    "word_count": len(doc.content.split()),
                    "score": doc.metadata.get("score", 0.0)
                }
            else:
                chunk_details = {
                    "chunk_id": chunk_id,
                    "kb_name": id,
                    "status": "not_found",
                    "message": f"Chunk with ID '{chunk_id}' not found in knowledge base '{id}'"
                }
        except Exception as e:
            logger.warning(f"Error searching for chunk '{chunk_id}': {e}")
            chunk_details = {
                "chunk_id": chunk_id,
                "kb_name": id,
                "status": "error",
                "message": f"Error retrieving chunk details: {str(e)}"
            }
        
        logger.info(f"Retrieved details for chunk '{chunk_id}' from KB '{id}'")
        return chunk_details
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting chunk details for '{chunk_id}' in KB '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error getting chunk details: {str(e)}")


@router.get("/{id}/statistics")
async def get_kb_detailed_statistics(id: str = Path(...)):
    """Get detailed statistics and analytics for a knowledge base."""
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
        
        # Get comprehensive statistics directly from KB
        stats = kb.get_stats()
        files_data = []
        for file_path in kb.source_paths:
            try:
                file_info = await get_file_metadata(file_path)
                files_data.append(file_info)
            except Exception as e:
                logger.warning(f"Could not get file info for '{file_path}': {e}")
        
        # Create basic statistics
        basic_stats = {
            "total_documents": stats.get("total_documents", 0),
            "total_chunks": stats.get("total_chunks", 0),
            "file_count": len(files_data),
            "last_updated": stats.get("last_updated"),
            "index_size_mb": stats.get("index_size_mb", 0),
            "avg_chunk_size": stats.get("avg_chunk_size", 0),
            "search_type": kb.search_type.value,
            "embedding_model": "sentence-transformers/all-MiniLM-L6-v2",
            "status": stats.get("status", "unknown"),
            "initialized": stats.get("initialized", False)
        }
        
        # Create content summary from available data
        content_summary = {
            "kb_name": id,
            "status": stats.get("status", "unknown"),
            "files": {file_data["filename"]: file_data for file_data in files_data},
            "content_stats": {
                "total_documents": stats.get("total_documents", 0),
                "total_chunks": stats.get("total_chunks", 0),
                "avg_chunk_size": stats.get("avg_chunk_size", 0),
                "index_size_mb": stats.get("index_size_mb", 0.0)
            }
        }
        
        # Combine statistics
        detailed_stats = {
            "basic_statistics": basic_stats,
            "content_summary": content_summary,
            "generation_timestamp": datetime.now(timezone.utc).isoformat()
        }
        
        logger.info(f"Generated detailed statistics for knowledge base '{id}'")
        return detailed_stats
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting detailed statistics for KB '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error getting detailed statistics: {str(e)}")


@doc_router.get("/document")
async def get_document_content(file_path: str = Query(..., description="Path to the document file")):
    """Get full document content for viewing in the document modal."""
    try:
        # Validate file path
        if not file_path:
            raise HTTPException(status_code=400, detail="file_path parameter is required")
        
        # Security check - ensure file path is safe
        file_path = os.path.normpath(file_path)
        if '..' in file_path or file_path.startswith('/'):
            raise HTTPException(status_code=400, detail="Invalid file path")
        
        # Check if file exists
        if not os.path.exists(file_path):
            raise HTTPException(status_code=404, detail=f"Document not found: {file_path}")
        
        # Get file info
        file_stat = os.stat(file_path)
        file_size = file_stat.st_size
        last_modified = file_stat.st_mtime
        
        # Determine file type
        mime_type, _ = mimetypes.guess_type(file_path)
        file_extension = PathLib(file_path).suffix.lower()
        
        # Read file content
        try:
            # Try UTF-8 first
            with open(file_path, 'r', encoding='utf-8') as f:
                content = f.read()
            encoding = 'utf-8'
        except UnicodeDecodeError:
            try:
                # Fallback to latin-1
                with open(file_path, 'r', encoding='latin-1') as f:
                    content = f.read()
                encoding = 'latin-1'
            except Exception:
                # Last resort - read as binary and decode errors
                with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                    content = f.read()
                encoding = 'utf-8-ignore'
        
        # Determine file type name
        file_type_map = {
            '.txt': 'text',
            '.md': 'markdown', 
            '.pdf': 'pdf',
            '.doc': 'word',
            '.docx': 'word',
            '.html': 'html',
            '.json': 'json',
            '.csv': 'csv',
            '.xlsx': 'excel'
        }
        file_type = file_type_map.get(file_extension, 'document')
        
        # Return document data in the format expected by DocumentViewerModal
        return {
            "filename": os.path.basename(file_path),
            "file_path": file_path,
            "content": content,
            "size": file_size,
            "last_modified": last_modified,
            "file_type": file_type,
            "encoding": encoding
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching document '{file_path}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error reading document: {str(e)}")