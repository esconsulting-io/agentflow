from fastapi import HTTPException, Path  # type: ignore

from framework.knowledge.knowledge_base import KnowledgeBase

from app.endpoints.knowledge_bases import logger, router


@router.get("")
async def list_knowledge_bases():
    try:
        all_kbs = KnowledgeBase.list()
        kb_info_list = []
        for kb in all_kbs:
            kb_info = kb.to_dict()
            kb_stats = kb.get_stats()

            agents_using = []
            agent_access = []
            try:
                from main import agent_registry

                for agent_id, agent in agent_registry.list_all():
                    if hasattr(agent, "knowledge_bases") and getattr(
                        agent, "knowledge_bases", None
                    ):
                        kb_list = getattr(agent, "knowledge_bases", [])
                        if kb.name in kb_list:
                            agents_using.append(agent.name)
                            agent_access.append(agent.name)
            except Exception as e:
                logger.warning(
                    f"Could not determine agent usage for KB '{kb.name}': {e}"
                )

            kb_info.update(
                {
                    "id": kb.id,
                    "file_count": len(kb.source_paths),
                    "chunk_count": kb_stats.get("total_chunks", 0),
                    "created_at": kb_stats.get("created_at", "2024-01-01T00:00:00Z"),
                    "updated_at": kb_stats.get("updated_at", "2024-01-01T00:00:00Z"),
                    "search_type": (
                        kb.search_type.value
                        if hasattr(kb.search_type, "value")
                        else kb.search_type
                    ),
                    "top_k": kb.top_k,
                    "similarity_threshold": kb.similarity_threshold,
                    "agents_using": agents_using,
                    "agent_access": agent_access,
                    "enable_reranking": kb.enable_reranking,
                    "enable_query_rewrite": kb.enable_query_rewriting,
                    "enable_query_expansion": True,
                    "enable_hyde": True,
                    "enable_surrounding_chunks": True,
                }
            )

            if "defaults" in kb_info:
                del kb_info["defaults"]

            kb_info_list.append(kb_info)

        logger.info(f"Returning {len(kb_info_list)} knowledge bases")
        return kb_info_list
    except Exception as e:
        logger.error(f"Error listing knowledge bases: {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail=f"Error listing knowledge bases: {str(e)}"
        )


@router.get("/{id}")
async def get_knowledge_base(id: str = Path(...)):
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(
                status_code=404, detail=f"Knowledge base '{id}' not found"
            )

        kb_info = kb.to_dict()
        kb_stats = kb.get_stats()

        files_data: list[dict] = []
        total_size = 0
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
            from main import agent_registry

            for agent_id, agent in agent_registry.list_all():
                if hasattr(agent, "knowledge_bases") and getattr(
                    agent, "knowledge_bases", None
                ):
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
                "search_type": (
                    kb.search_type.value
                    if hasattr(kb.search_type, "value")
                    else kb.search_type
                ),
                "top_k": kb.top_k,
                "similarity_threshold": kb.similarity_threshold,
                "agents_using": agents_using,
                "agent_access": agent_access,
                "processing_stats": {
                    "total_files": len(files_data),
                    "total_chunks": total_chunks,
                    "total_characters": total_size,
                    "total_words": total_size // 5,
                    "avg_chunk_size": kb_stats.get("avg_chunk_size", 500),
                },
                "enable_reranking": kb.enable_reranking,
                "enable_query_rewrite": kb.enable_query_rewriting,
                "enable_query_expansion": True,
                "enable_hyde": True,
                "enable_surrounding_chunks": True,
            }
        )

        if "defaults" in kb_info:
            del kb_info["defaults"]

        return kb_info
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting knowledge base '{id}': {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail=f"Error getting knowledge base: {str(e)}"
        )
