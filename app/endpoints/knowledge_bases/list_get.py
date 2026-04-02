import asyncio

import sqlalchemy as sa
from fastapi import Depends, HTTPException, Path  # type: ignore

from app.endpoints.knowledge_bases import logger, router
from framework.database.connection import get_database
from framework.database.migration_models import KnowledgeBaseModel
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.middleware.auth0_middleware import Auth0User, get_optional_user


def _agents_using_kb(kb_name: str, loaded_agents: list) -> list[str]:
    """Return names of agents that have a given KB assigned."""
    names = []
    for agent in loaded_agents:
        kb_list = getattr(agent, "knowledge_bases", None)
        if kb_list and kb_name in kb_list:
            names.append(agent.name)
    return names


async def _load_agents_for_kb_usage() -> list:
    """Load all active agents for KB-usage lookups."""
    try:
        from app.endpoints.shared import get_agent_registry

        registry = get_agent_registry()
        agent_configs = await registry.list_active_agents()
        results = await asyncio.gather(
            *(registry.get_agent_by_id(cfg.agent_id, use_cache=True) for cfg in agent_configs),
            return_exceptions=True,
        )
        return [a for a in results if a is not None and not isinstance(a, Exception)]
    except Exception as e:
        logger.warning(f"Could not load agents for KB usage lookup: {e}")
        return []


@router.get("")
async def list_knowledge_bases(current_user: Auth0User | None = Depends(get_optional_user)):
    try:
        # Load KBs from database
        db = await get_database()
        async with db.async_session_factory() as session:
            if current_user:
                # Authenticated: show all KBs in tenant's database
                query = sa.select(KnowledgeBaseModel).limit(100)
            else:
                # Unauthenticated: show only public KBs
                query = sa.select(KnowledgeBaseModel).where(KnowledgeBaseModel.is_public).limit(100)

            result = await session.execute(query)
            kb_records = result.scalars().all()

        # Load and initialize all KBs concurrently
        async def _load_kb(record_id: str) -> KnowledgeBase | None:
            kb = await KnowledgeBase.load_from_database(record_id)
            if not kb:
                return None
            if not kb._initialized:
                try:
                    await kb.initialize()
                except Exception as e:
                    logger.debug(f"Could not initialize KB '{kb.name}': {e}")
            return kb

        loaded = await asyncio.gather(*(_load_kb(r.id) for r in kb_records), return_exceptions=True)
        all_kbs = [kb for kb in loaded if isinstance(kb, KnowledgeBase)]

        # Load agents + all KB stats concurrently
        all_agents, all_stats = await asyncio.gather(
            _load_agents_for_kb_usage(),
            asyncio.gather(*(kb.get_stats() for kb in all_kbs), return_exceptions=True),
        )

        kb_info_list = []
        stats_errors = 0
        for kb, kb_stats in zip(all_kbs, all_stats, strict=True):
            if isinstance(kb_stats, Exception):
                stats_errors += 1
                kb_stats = {}

            kb_info = kb.to_dict()

            # Get actual file count from PGVector
            file_count = 0
            try:
                if kb.vector_db_type == "pgvector" and kb._initialized:
                    documents = await kb.vector_db.list_documents()
                    file_count = len(documents)
                else:
                    file_count = len(kb.source_paths)
            except Exception:
                stats_errors += 1
                file_count = len(kb.source_paths)

            kb_info.update(
                {
                    "id": kb.id,
                    "file_count": file_count,
                    "chunk_count": kb_stats.get("total_chunks", 0),
                    "created_at": kb_stats.get("created_at", "2024-01-01T00:00:00Z"),
                    "updated_at": kb_stats.get("updated_at", "2024-01-01T00:00:00Z"),
                    "agents_using": _agents_using_kb(kb.name, all_agents),
                    "is_public": kb.is_public,
                    "created_by_user_id": kb.created_by_user_id,
                }
            )

            if "defaults" in kb_info:
                del kb_info["defaults"]

            kb_info_list.append(kb_info)

        if stats_errors:
            logger.warning("KB listing: %d stat/file-count lookups failed", stats_errors)
        logger.info(f"Returning {len(kb_info_list)} knowledge bases")
        return kb_info_list
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing knowledge bases: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error listing knowledge bases: {str(e)}") from e


@router.get("/{id}")
async def get_knowledge_base(id: str = Path(...), current_user: Auth0User | None = Depends(get_optional_user)):
    try:
        # Load KB from database (PGVector migration requirement)
        kb = await KnowledgeBase.load_from_database(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")

        # Verify access - in database-per-tenant architecture, all KBs in database are accessible
        # For unauthenticated users, only allow public KBs
        if not current_user and not kb.is_public:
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

                    files_data.append(
                        {
                            "filename": filename,
                            "filepath": doc["source_file"] or doc["document_id"],
                            "document_id": doc["document_id"],
                            "s3_key": doc.get("s3_key"),
                            "file_hash": doc.get("file_hash"),
                            "chunk_count": doc.get("chunk_count", 0),
                            "size_bytes": 0,  # Not tracked in PGVector
                        }
                    )
                    # Estimate size from chunk count
                    total_size += doc.get("chunk_count", 0) * 500  # Rough estimate
            except Exception as e:
                logger.error(f"Error getting files from PGVector for KB '{id}': {e}")
        else:
            # Fallback to source_paths for non-PGVector KBs
            from framework.utils.file_utils import get_file_metadata

            file_results = await asyncio.gather(
                *(get_file_metadata(fp) for fp in kb.source_paths),
                return_exceptions=True,
            )
            for file_path, file_result in zip(kb.source_paths, file_results, strict=True):
                if isinstance(file_result, Exception):
                    logger.warning(f"Could not get file info for '{file_path}': {file_result}")
                else:
                    files_data.append(file_result)
                    total_size += file_result.get("size_bytes", 0)

        total_chunks = kb_stats.get("total_chunks", 0)
        agents_using = _agents_using_kb(kb.name, await _load_agents_for_kb_usage())

        kb_info.update(
            {
                "id": kb.id,
                "file_count": len(files_data),
                "chunk_count": total_chunks,
                "created_at": kb_stats.get("created_at", "2024-01-01T00:00:00Z"),
                "updated_at": kb_stats.get("updated_at", "2024-01-01T00:00:00Z"),
                "agents_using": agents_using,
                "files": files_data,
                "processing_stats": {
                    "total_files": len(files_data),
                    "total_chunks": total_chunks,
                    "total_characters": total_size,
                    "total_words": total_size // 5,
                    "avg_chunk_size": kb_stats.get("avg_chunk_size", 500),
                },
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
