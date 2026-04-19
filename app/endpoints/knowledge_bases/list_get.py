import asyncio
import uuid as _uuid

from fastapi import Depends, HTTPException, Path  # type: ignore
import sqlalchemy as sa
from sqlalchemy import text

from app.endpoints.knowledge_bases import logger, router
from app.endpoints.knowledge_bases.helpers import ensure_kb_initialized, serialize_kb_summary
from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.database.connection import get_database
from framework.database.migration_models import KnowledgeBaseModel
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.middleware.auth0_middleware import Auth0User, get_optional_user


async def _get_agents_by_kb(kb_ids: list[str]) -> dict[str, list[str]]:
    """Return {kb_id: [agent_name, ...]} from agent_knowledge_bases + agents tables."""
    if not kb_ids:
        return {}

    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            text(
                "SELECT ak.knowledge_base_id::text, a.name "
                "FROM agent_knowledge_bases ak JOIN agents a ON ak.agent_id = a.agent_id "
                "WHERE ak.is_active = true AND a.is_active = true "
                "AND ak.knowledge_base_id = ANY(:kb_ids)"
            ),
            {"kb_ids": [_uuid.UUID(kid) for kid in kb_ids]},
        )
        rows = result.all()

    mapping: dict[str, list[str]] = {}
    for kb_id_str, agent_name in rows:
        mapping.setdefault(kb_id_str, []).append(agent_name)
    return mapping


@router.get("")
async def list_knowledge_bases(current_user: Auth0User | None = Depends(get_optional_user)):
    try:
        db = await get_database()
        async with db.async_session_factory() as session:
            if current_user:
                query = sa.select(KnowledgeBaseModel).limit(100)
            else:
                query = sa.select(KnowledgeBaseModel).where(KnowledgeBaseModel.is_public).limit(100)

            result = await session.execute(query)
            kb_records = result.scalars().all()

        sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

        async def _summarize(record_id: str) -> dict | None:
            async with sem:
                kb = await KnowledgeBase.load_from_database(record_id)
                if not kb:
                    return None
                return await serialize_kb_summary(kb)

        summaries = await asyncio.gather(
            *(_summarize(r.id) for r in kb_records),
            return_exceptions=True,
        )
        kb_info_list = [s for s in summaries if isinstance(s, dict)]
        failed = sum(1 for s in summaries if isinstance(s, Exception))

        agents_map = await _get_agents_by_kb([info["id"] for info in kb_info_list])
        for info in kb_info_list:
            info["agents"] = agents_map.get(info["id"], [])

        if failed:
            logger.warning(f"KB listing: {failed} KB(s) failed to load/serialize")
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

        await ensure_kb_initialized(kb)
        kb_info = kb.to_dict()
        kb_stats = await kb.get_stats()

        files_data: list[dict] = []
        total_size = 0

        if kb.vector_db_type == "pgvector" and kb._initialized:
            try:
                from pathlib import Path as PathLibPath

                documents = await kb.vector_db.list_documents()
                for doc in documents:
                    filename = PathLibPath(doc["source_file"]).name if doc["source_file"] else doc["document_id"]
                    files_data.append(
                        {
                            "filename": filename,
                            "filepath": doc["source_file"] or doc["document_id"],
                            "document_id": doc["document_id"],
                            "s3_key": doc.get("s3_key"),
                            "file_hash": doc.get("file_hash"),
                            "chunk_count": doc.get("chunk_count", 0),
                            "size_bytes": 0,
                        }
                    )
                    total_size += doc.get("chunk_count", 0) * 500
            except (RuntimeError, OSError) as e:
                logger.error(f"Error getting files from PGVector for KB '{id}': {e}")
        else:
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

        total_chunks = kb_stats["total_chunks"]
        agents_map = await _get_agents_by_kb([kb.id])

        kb_info.pop("defaults", None)
        kb_info.update(
            {
                "id": kb.id,
                "file_count": len(files_data),
                "chunk_count": total_chunks,
                "created_at": kb_stats["created_at"],
                "updated_at": kb_stats["updated_at"],
                "agents": agents_map.get(kb.id, []),
                "files": files_data,
                "processing_stats": {
                    "total_files": len(files_data),
                    "total_chunks": total_chunks,
                    "total_characters": total_size,
                    "total_words": total_size // 5,
                    "avg_chunk_size": kb.chunk_size,
                },
                "is_public": kb.is_public,
                "created_by_user_id": kb.created_by_user_id,
            }
        )

        return kb_info
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting knowledge base '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error getting knowledge base: {str(e)}") from e
