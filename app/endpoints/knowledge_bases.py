"""Knowledge Base API Endpoints - Full CRUD Operations"""

from typing import List, Dict, Any, Optional
from fastapi import APIRouter, HTTPException, Query, Path, UploadFile, File, Form
from pydantic import BaseModel
from datetime import datetime, timezone

from framework.knowledge.registry import KnowledgeBaseRegistry
from framework.streaming.enhanced_logger import get_logger
from services.knowledge_base_service import KnowledgeBaseService

logger = get_logger()

# Create router for knowledge base endpoints  
router = APIRouter(prefix="/knowledge-bases", tags=["knowledge-bases"])

# Create a separate router for the knowledge document endpoint (for legacy compatibility)
doc_router = APIRouter(prefix="/knowledge", tags=["knowledge-documents"])

# Initialize service layer
kb_service = KnowledgeBaseService()


class KnowledgeBaseInfo(BaseModel):
    """Knowledge base information for list responses."""
    name: str
    description: str
    tags: List[str] = []
    group: str = "Knowledge Bases"
    icon: str = "circle-stack"
    default_search_type: str = "semantic"
    top_k: int = 5
    similarity_threshold: float = 0.7
    total_documents: Optional[int] = None
    file_count: Optional[int] = None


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


class SearchRequest(BaseModel):
    """Request for knowledge base search functionality."""
    query: str
    search_type: str = "semantic"
    top_k: int = 5


class CreateKnowledgeBaseRequest(BaseModel):
    """Request to create a new knowledge base."""
    name: str
    description: str
    tags: List[str] = []
    group: str = "Knowledge Bases"
    search_type: str = "semantic"
    top_k: int = 5
    similarity_threshold: float = 0.7
    chunk_size: int = 500
    chunk_overlap: int = 50
    enable_query_rewrite: bool = False
    enable_query_expansion: bool = False
    enable_hyde: bool = False


class UpdateKnowledgeBaseRequest(BaseModel):
    """Request to update knowledge base configuration."""
    description: Optional[str] = None
    tags: Optional[List[str]] = None
    group: Optional[str] = None
    search_type: Optional[str] = None
    top_k: Optional[int] = None
    similarity_threshold: Optional[float] = None
    enable_query_rewrite: Optional[bool] = None
    enable_query_expansion: Optional[bool] = None
    enable_hyde: Optional[bool] = None


@router.get("")
async def list_knowledge_bases():
    """List all available knowledge bases with metadata."""
    try:
        all_kbs = KnowledgeBaseRegistry.list_all()
        
        kb_info_list = []
        for kb in all_kbs:
            # Get real statistics from the service
            try:
                kb_stats = await kb_service.get_kb_statistics(kb.name)
                files_data = await kb_service.get_kb_files(kb.name)
            except Exception as e:
                logger.warning(f"Could not get stats for KB '{kb.name}': {e}")
                kb_stats = {"total_chunks": 0, "created_at": "2024-01-01T00:00:00Z", "updated_at": "2024-01-01T00:00:00Z"}
                files_data = []
            
            kb_info = {
                "id": kb.name,  # Use name as ID
                "name": kb.name,
                "description": kb.description,
                "search_type": kb.search_type.value,
                "top_k": kb.top_k,
                "similarity_threshold": kb.similarity_threshold,
                "group": kb.group or "Knowledge Bases",
                "icon": kb.icon or "circle-stack",
                "agent_access": await _get_agents_using_kb(kb.name),
                "file_count": len(files_data),  # Real file count
                "chunk_count": kb_stats.get("total_chunks", 0),  # Real chunk count
                "created_at": kb_stats.get("created_at", "2024-01-01T00:00:00Z"),
                "updated_at": kb_stats.get("updated_at", "2024-01-01T00:00:00Z")
            }
            kb_info_list.append(kb_info)
        
        logger.info(f"Returning {len(kb_info_list)} knowledge bases")
        return kb_info_list
        
    except Exception as e:
        logger.error(f"Error listing knowledge bases: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error listing knowledge bases: {str(e)}")


@router.get("/{kb_name}")
async def get_knowledge_base(kb_name: str = Path(...)):
    """Get detailed information about a specific knowledge base."""
    try:
        kb = KnowledgeBaseRegistry.get(kb_name)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_name}' not found")
        
        # Get real statistics and file data
        try:
            kb_stats = await kb_service.get_kb_statistics(kb_name)
            files_data = await kb_service.get_kb_files(kb_name)
        except Exception as e:
            logger.warning(f"Could not get stats for KB '{kb_name}': {e}")
            kb_stats = {"total_chunks": 0, "created_at": "2024-01-01T00:00:00Z", "updated_at": "2024-01-01T00:00:00Z"}
            files_data = []
        
        # Calculate processing stats from real data (files_data is list of dicts)
        total_size = sum(f.get("size_bytes", 0) for f in files_data)
        total_chunks = kb_stats.get("total_chunks", 0)
        
        return {
            "id": kb.name,  # Use name as ID
            "name": kb.name,
            "description": kb.description,
            "search_type": kb.search_type.value,
            "top_k": kb.top_k,
            "similarity_threshold": kb.similarity_threshold,
            "group": kb.group or "Knowledge Bases",
            "icon": kb.icon or "circle-stack",
            "agent_access": await _get_agents_using_kb(kb_name),
            "file_count": len(files_data),  # Real file count
            "chunk_count": total_chunks,  # Real chunk count
            "created_at": kb_stats.get("created_at", "2024-01-01T00:00:00Z"),
            "updated_at": kb_stats.get("updated_at", "2024-01-01T00:00:00Z"),
            "agents_using": await _get_agents_using_kb(kb_name),
            "processing_stats": {
                "total_files": len(files_data),
                "total_chunks": total_chunks,
                "total_characters": total_size,  # Use file size as approximation
                "total_words": total_size // 5,  # Rough word count estimate
                "avg_chunk_size": kb_stats.get("avg_chunk_size", 500)  # Default chunk size
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting knowledge base '{kb_name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error getting knowledge base: {str(e)}")


@router.get("/{kb_name}/files", response_model=List[FileInfo])
async def list_kb_files(kb_name: str = Path(...)):
    """List all source files in a knowledge base."""
    try:
        kb = KnowledgeBaseRegistry.get(kb_name)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_name}' not found")
        
        files = await _get_kb_files(kb_name)
        logger.info(f"Returning {len(files)} files for knowledge base '{kb_name}'")
        return files
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing files for KB '{kb_name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error listing files: {str(e)}")


@router.get("/{kb_name}/content")
async def browse_kb_content(
    kb_name: str = Path(...),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    source_file: Optional[str] = Query(None)
):
    """Browse document chunks in a knowledge base with pagination."""
    try:
        kb = KnowledgeBaseRegistry.get(kb_name)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_name}' not found")
        
        content_result = await _browse_kb_content(kb_name, page, page_size, source_file)
        logger.info(f"Returning page {page} of content for knowledge base '{kb_name}'")
        return content_result
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error browsing content for KB '{kb_name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error browsing content: {str(e)}")


@router.post("/{kb_name}/search")
async def search_knowledge_base(
    search_request: SearchRequest,
    kb_name: str = Path(...),
):
    """Search a knowledge base."""
    try:
        kb = KnowledgeBaseRegistry.get(kb_name)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_name}' not found")
        
        # Use BaseKnowledgeBase.search() directly
        documents = await kb.search(
            query=search_request.query,
            top_k=search_request.top_k,
            search_type=search_request.search_type
        )
        
        # Format results for API response
        results = []
        for i, doc in enumerate(documents):
            chunk = {
                "id": getattr(doc, 'id', f"doc_{i}"),
                "content": doc.content,
                "metadata": getattr(doc, 'metadata', {}),
                "source_file": getattr(doc, 'metadata', {}).get('source_file', getattr(doc, 'source', 'unknown')),
                "chunk_index": getattr(doc, 'metadata', {}).get('chunk_number', i),
                "char_count": len(doc.content),
                "word_count": len(doc.content.split())
            }
            
            score = doc.score if hasattr(doc, 'score') and doc.score is not None else 0.0
            results.append({
                "chunk": chunk,
                "score": score
            })
        
        # Sort by score (highest first)
        results.sort(key=lambda x: x["score"], reverse=True)
        
        logger.info(f"Search completed for KB '{kb_name}' with query: '{search_request.query[:50]}...' - {len(results)} results")
        
        return {
            "results": results,
            "total_results": len(results),
            "search_metadata": {
                "query": search_request.query,
                "search_type": search_request.search_type,
                "top_k": search_request.top_k,
                "similarity_threshold": kb.similarity_threshold
            }
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error searching KB '{kb_name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error searching knowledge base: {str(e)}")


# Helper functions (placeholder implementations)
async def _get_agents_using_kb(kb_name: str) -> List[str]:
    """Get list of agents using this knowledge base."""
    from framework.registry import agent_registry
    
    agents_using = []
    for agent_name, agent in agent_registry.items():
        try:
            if hasattr(agent, 'list_knowledge_bases'):
                kb_names = agent.list_knowledge_bases()
                if kb_name in kb_names:
                    agents_using.append(agent_name)
        except Exception as e:
            logger.warning(f"Error checking KB usage for agent '{agent_name}': {e}")
    
    return agents_using


async def _get_kb_files(kb_name: str) -> List[FileInfo]:
    """Get file information for a knowledge base using the service layer.""" 
    files_data = await kb_service.get_kb_files(kb_name)
    
    return [
        FileInfo(
            filename=file_data["filename"],
            filepath=file_data["filepath"],
            size_bytes=file_data["size_bytes"],
            size_mb=file_data["size_mb"],
            file_type=file_data["file_type"],
            chunk_count=file_data.get("chunk_count"),
            last_modified=file_data["last_modified"],
            processing_status=file_data["processing_status"]
        )
        for file_data in files_data
    ]


async def _browse_kb_content(kb_name: str, page: int, page_size: int, source_file: Optional[str]) -> Dict[str, Any]:
    """Browse knowledge base content with pagination using the service layer."""
    return await kb_service.browse_kb_content(kb_name, page, page_size, source_file)





@router.post("", status_code=201)
async def create_knowledge_base(
    files: List[UploadFile] = File(...),
    name: str = Form(...),
    description: str = Form(...),
    tags: str = Form(""),  # Comma-separated tags
    group: str = Form("Knowledge Bases"),
    search_type: str = Form("semantic"),
    top_k: int = Form(5),
    similarity_threshold: float = Form(0.7),
    chunk_size: int = Form(500),
    chunk_overlap: int = Form(50)
):
    """Create a new knowledge base from uploaded files."""
    try:
        # Validate request
        if not files:
            raise HTTPException(status_code=400, detail="At least one file must be provided")
        
        # Check if KB name already exists
        existing_kb = KnowledgeBaseRegistry.get(name)
        if existing_kb:
            raise HTTPException(status_code=409, detail=f"Knowledge base '{name}' already exists")
        
        # Parse tags
        parsed_tags = [tag.strip() for tag in tags.split(",") if tag.strip()] if tags else []
        
        # Create request object
        request = CreateKnowledgeBaseRequest(
            name=name,
            description=description,
            tags=parsed_tags,
            group=group,
            search_type=search_type,
            top_k=top_k,
            similarity_threshold=similarity_threshold,
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap
        )
        
        # Create new KB (placeholder for now)
        new_kb = await _create_knowledge_base(request, files)
        
        logger.info(f"Created new knowledge base '{name}' with {len(files)} files")
        return new_kb
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating knowledge base '{name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error creating knowledge base: {str(e)}")


@router.put("/{kb_name}")
async def update_knowledge_base(
    request: UpdateKnowledgeBaseRequest,
    kb_name: str = Path(...),
):
    """Update knowledge base configuration."""
    try:
        # Get existing KB
        kb = KnowledgeBaseRegistry.get(kb_name)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_name}' not found")
        
        # Update KB configuration (placeholder for now)
        updated_kb = await _update_knowledge_base(kb_name, request)
        
        logger.info(f"Updated knowledge base '{kb_name}'")
        return updated_kb
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating knowledge base '{kb_name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error updating knowledge base: {str(e)}")


@router.delete("/{kb_name}")
async def delete_knowledge_base(
    kb_name: str = Path(...),
    force: bool = Query(False, description="Force deletion even if used by agents")
):
    """Delete a knowledge base and all its data."""
    try:
        # Get existing KB
        kb = KnowledgeBaseRegistry.get(kb_name)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_name}' not found")
        
        # Check if KB is in use
        agents_using = await _get_agents_using_kb(kb_name)
        if agents_using and not force:
            raise HTTPException(
                status_code=409, 
                detail=f"Knowledge base '{kb_name}' is used by agents: {', '.join(agents_using)}. Use force=true to delete anyway."
            )
        
        # Delete KB (placeholder for now)
        await _delete_knowledge_base(kb_name)
        
        logger.info(f"Deleted knowledge base '{kb_name}'")
        return {"message": f"Knowledge base '{kb_name}' deleted successfully"}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting knowledge base '{kb_name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error deleting knowledge base: {str(e)}")


@router.post("/{kb_name}/refresh")
async def refresh_knowledge_base(kb_name: str = Path(...)):
    """Refresh knowledge base from source files."""
    try:
        # Get existing KB
        kb = KnowledgeBaseRegistry.get(kb_name)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_name}' not found")
        
        # Refresh KB (placeholder for now)
        result = await _refresh_knowledge_base(kb_name)
        
        logger.info(f"Refreshed knowledge base '{kb_name}'")
        return result
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error refreshing knowledge base '{kb_name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error refreshing knowledge base: {str(e)}")


# Service integration for CRUD operations
async def _create_knowledge_base(request: CreateKnowledgeBaseRequest, files: List[UploadFile]) -> Dict[str, Any]:
    """Create a new knowledge base using the service layer."""
    return await kb_service.create_knowledge_base(
        name=request.name,
        description=request.description,
        files=files,
        tags=request.tags,
        group=request.group,
        search_type=request.search_type,
        top_k=request.top_k,
        similarity_threshold=request.similarity_threshold,
        chunk_size=request.chunk_size,
        chunk_overlap=request.chunk_overlap
    )


async def _update_knowledge_base(kb_name: str, request: UpdateKnowledgeBaseRequest) -> Dict[str, Any]:
    """Update knowledge base configuration using the service layer."""
    return await kb_service.update_knowledge_base(
        kb_name=kb_name,
        description=request.description,
        tags=request.tags,
        group=request.group,
        search_type=request.search_type,
        top_k=request.top_k,
        similarity_threshold=request.similarity_threshold
    )


async def _delete_knowledge_base(kb_name: str) -> None:
    """Delete a knowledge base using the service layer."""
    await kb_service.delete_knowledge_base(kb_name)


async def _refresh_knowledge_base(kb_name: str) -> Dict[str, Any]:
    """Refresh knowledge base from source files using the service layer."""
    return await kb_service.refresh_knowledge_base(kb_name)


@router.get("/{kb_name}/summary")
async def get_kb_content_summary(kb_name: str = Path(...)):
    """Get a comprehensive content summary for a knowledge base."""
    try:
        manager = KnowledgeBaseRegistry.get_manager(kb_name)
        if not manager:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_name}' not found")
        
        summary = await kb_service.get_kb_content_summary(kb_name)
        logger.info(f"Generated content summary for knowledge base '{kb_name}'")
        return summary
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting content summary for KB '{kb_name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error getting content summary: {str(e)}")


@router.post("/{kb_name}/patterns")
async def search_content_patterns(
    patterns: List[str],
    kb_name: str = Path(...),
):
    """Search for specific content patterns across the knowledge base."""
    try:
        manager = KnowledgeBaseRegistry.get_manager(kb_name)
        if not manager:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_name}' not found")
        
        if not patterns:
            raise HTTPException(status_code=400, detail="At least one pattern must be provided")
        
        results = await kb_service.search_content_patterns(kb_name, patterns)
        logger.info(f"Searched {len(patterns)} patterns in knowledge base '{kb_name}'")
        return results
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error searching patterns in KB '{kb_name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error searching patterns: {str(e)}")


@router.get("/{kb_name}/chunks/{chunk_id}")
async def get_chunk_details(
    kb_name: str = Path(...),
    chunk_id: str = Path(...)
):
    """Get detailed information about a specific chunk."""
    try:
        kb = KnowledgeBaseRegistry.get(kb_name)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_name}' not found")
        
        chunk_details = await kb_service.get_chunk_details(kb_name, chunk_id)
        
        if "error" in chunk_details:
            raise HTTPException(status_code=404, detail=chunk_details["error"])
        
        logger.info(f"Retrieved details for chunk '{chunk_id}' from KB '{kb_name}'")
        return chunk_details
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting chunk details for '{chunk_id}' in KB '{kb_name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error getting chunk details: {str(e)}")


@router.get("/{kb_name}/statistics")
async def get_kb_detailed_statistics(kb_name: str = Path(...)):
    """Get detailed statistics and analytics for a knowledge base."""
    try:
        kb = KnowledgeBaseRegistry.get(kb_name)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{kb_name}' not found")
        
        # Get comprehensive statistics
        basic_stats = await kb_service.get_kb_statistics(kb_name)
        content_summary = await kb_service.get_kb_content_summary(kb_name)
        
        # Combine statistics
        detailed_stats = {
            "basic_statistics": basic_stats,
            "content_summary": content_summary,
            "generation_timestamp": datetime.now(timezone.utc).isoformat()
        }
        
        logger.info(f"Generated detailed statistics for knowledge base '{kb_name}'")
        return detailed_stats
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting detailed statistics for KB '{kb_name}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error getting detailed statistics: {str(e)}")


# =============================================================================
# DOCUMENT ENDPOINT (for DocumentViewerModal compatibility)
# =============================================================================

@doc_router.get("/document")
async def get_document_content(file_path: str = Query(..., description="Path to the document file")):
    """Get full document content for viewing in the document modal."""
    import os
    import mimetypes
    from pathlib import Path
    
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
        file_extension = Path(file_path).suffix.lower()
        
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