from fastapi import Depends, HTTPException, Path  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.middleware.auth0_middleware import Auth0User, get_optional_user
from framework.database.connection import get_database
from framework.database.migration_models import KnowledgeBaseModel

import asyncio
import sqlalchemy as sa


@router.get("")
async def list_knowledge_bases(
    current_user: Auth0User | None = Depends(get_optional_user)
):
    try:
        # Load KBs from database first
        db = await get_database()
        async with db.async_session_factory() as session:
            # If user is authenticated, filter by tenant; otherwise show only public KBs
            if current_user:
                query = sa.select(KnowledgeBaseModel).where(
                    sa.or_(
                        KnowledgeBaseModel.is_public == True,
                        KnowledgeBaseModel.tenant_id == current_user.tenant_id
                    )
                ).limit(100)
            else:
                query = sa.select(KnowledgeBaseModel).where(
                    KnowledgeBaseModel.is_public == True
                ).limit(100)
            
            result = await session.execute(query)
            kb_records = result.scalars().all()
        
        # Load each KB from database and cache in memory
        all_kbs = []
        for record in kb_records:
            kb = await KnowledgeBase.load_from_database(record.id)
            if kb:
                # Ensure KB is initialized to access vector_db for stats
                if not kb._initialized:
                    try:
                        await kb.initialize()
                    except Exception as e:
                        logger.warning(f"Could not initialize KB '{kb.name}': {e}")
                all_kbs.append(kb)
        
        kb_info_list = []
        for kb in all_kbs:
            kb_info = kb.to_dict()
            kb_stats = await kb.get_stats()

            # Get actual file count from PGVector
            file_count = 0
            try:
                if kb.vector_db_type == "pgvector" and kb._initialized:
                    documents = await kb.vector_db.list_documents()
                    file_count = len(documents)
                else:
                    # Fallback to source_paths for non-PGVector KBs
                    file_count = len(kb.source_paths)
            except Exception as e:
                logger.warning(f"Could not get file count for KB '{kb.name}': {e}")
                file_count = len(kb.source_paths)

            agents_using = []
            agent_access = []
            try:
                from app.endpoints.shared import get_agent_registry

                registry = get_agent_registry()
                agent_configs = await registry.list_active_agents()
                loaded_agents = await asyncio.gather(
                    *(registry.get_agent_by_id(cfg.agent_id, use_cache=True) for cfg in agent_configs),
                    return_exceptions=True,
                )
                for agent in loaded_agents:
                    if isinstance(agent, Exception) or agent is None:
                        continue
                    if hasattr(agent, "knowledge_bases") and getattr(agent, "knowledge_bases", None):
                        kb_list = getattr(agent, "knowledge_bases", [])
                        if kb.name in kb_list:
                            agents_using.append(agent.name)
                            agent_access.append(agent.name)
            except Exception as e:
                logger.warning(f"Could not determine agent usage for KB '{kb.name}': {e}")

            kb_info.update(
                {
                    "id": kb.id,
                    "file_count": file_count,
                    "chunk_count": kb_stats.get("total_chunks", 0),
                    "created_at": kb_stats.get("created_at", "2024-01-01T00:00:00Z"),
                    "updated_at": kb_stats.get("updated_at", "2024-01-01T00:00:00Z"),
                    "agents_using": agents_using,
                    "agent_access": agent_access,
                    "tenant_id": kb.tenant_id,
                    "is_public": kb.is_public,
                    "created_by_user_id": kb.created_by_user_id,
                }
            )

            if "defaults" in kb_info:
                del kb_info["defaults"]

            kb_info_list.append(kb_info)

        logger.info(f"Returning {len(kb_info_list)} knowledge bases")
        return kb_info_list
    except Exception as e:
        logger.error(f"Error listing knowledge bases: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error listing knowledge bases: {str(e)}") from e


@router.get("/{id}")
async def get_knowledge_base(
    id: str = Path(...),
    current_user: Auth0User | None = Depends(get_optional_user)
):
    try:
        # Load KB from database (PGVector migration requirement)
        kb = await KnowledgeBase.load_from_database(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
        
        # Verify access - if authenticated, check tenant; if not, only allow public KBs
        if current_user:
            if not kb.is_accessible_by_tenant(current_user.tenant_id):
                raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")
        else:
            # Unauthenticated users can only access public KBs
            if not kb.is_public:
                raise HTTPException(status_code=401, detail="Authentication required for private knowledge bases")

        kb_info = kb.to_dict()
        
        # Ensure KB is initialized to access vector_db
        if not kb._initialized:
            try:
                await kb.initialize()
            except Exception as e:
                logger.warning(f"Could not initialize KB '{kb.name}': {e}")
        
        kb_stats = await kb.get_stats()

        files_data: list[dict] = []
        total_size = 0
        
        # Get files from PGVector for database-backed KBs
        if kb.vector_db_type == "pgvector" and kb._initialized:
            try:
                documents = await kb.vector_db.list_documents()
                for doc in documents:
                    # Build file info from PGVector data
                    from pathlib import Path as PathLibPath
                    filename = PathLibPath(doc["source_file"]).name if doc["source_file"] else doc["document_id"]
                    
                    files_data.append({
                        "filename": filename,
                        "filepath": doc["source_file"] or doc["document_id"],
                        "document_id": doc["document_id"],
                        "s3_key": doc.get("s3_key"),
                        "file_hash": doc.get("file_hash"),
                        "chunk_count": doc.get("chunk_count", 0),
                        "size_bytes": 0,  # Not tracked in PGVector
                    })
                    # Estimate size from chunk count
                    total_size += doc.get("chunk_count", 0) * 500  # Rough estimate
            except Exception as e:
                logger.error(f"Error getting files from PGVector for KB '{id}': {e}")
        else:
            # Fallback to source_paths for non-PGVector KBs
            for file_path in kb.source_paths:
                try:
                    from framework.utils.file_utils import get_file_metadata

                    file_info = await get_file_metadata(file_path)
                    files_data.append(file_info)
                    total_size += file_info.get("size_bytes", 0)
                except Exception as e:
                    logger.warning(f"Could not get file info for '{file_path}': {e}")

        total_chunks = kb_stats.get("total_chunks", 0)

        agents_using = []
        agent_access = []
        try:
            from app.endpoints.shared import get_agent_registry

            registry = get_agent_registry()
            agent_configs = await registry.list_active_agents()
            loaded_agents = await asyncio.gather(
                *(registry.get_agent_by_id(cfg.agent_id, use_cache=True) for cfg in agent_configs),
                return_exceptions=True,
            )
            for agent in loaded_agents:
                if isinstance(agent, Exception) or agent is None:
                    continue
                if hasattr(agent, "knowledge_bases") and getattr(agent, "knowledge_bases", None):
                    kb_list = getattr(agent, "knowledge_bases", [])
                    if kb.name in kb_list:
                        agents_using.append(agent.name)
                        agent_access.append(agent.name)
        except Exception as e:
            logger.warning(f"Could not determine agent usage for KB '{id}': {e}")

        kb_info.update(
            {
                "id": kb.id,
                "file_count": len(files_data),
                "chunk_count": total_chunks,
                "created_at": kb_stats.get("created_at", "2024-01-01T00:00:00Z"),
                "updated_at": kb_stats.get("updated_at", "2024-01-01T00:00:00Z"),
                "agents_using": agents_using,
                "agent_access": agent_access,
                "files": files_data,
                "processing_stats": {
                    "total_files": len(files_data),
                    "total_chunks": total_chunks,
                    "total_characters": total_size,
                    "total_words": total_size // 5,
                    "avg_chunk_size": kb_stats.get("avg_chunk_size", 500),
                },
                "tenant_id": kb.tenant_id,
                "is_public": kb.is_public,
                "created_by_user_id": kb.created_by_user_id,
            }
        )

        if "defaults" in kb_info:
            del kb_info["defaults"]

        return kb_info
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting knowledge base '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error getting knowledge base: {str(e)}") from e
