from typing import Dict, Any
from fastapi import HTTPException, Path  # type: ignore

from framework.knowledge.knowledge_base import KnowledgeBase
from . import router, logger


class SearchRequestModel:  # mirror minimal fields to avoid tight coupling
    query: str
    search_type: str
    top_k: int
    similarity_threshold: float


@router.post("/{id}/search")
async def search_knowledge_base(search_request: Dict[str, Any], id: str = Path(...)):
    try:
        from tools.internal.retrieval import search_knowledge_bases

        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")

        sr = search_request
        result = await search_knowledge_bases(
            query=sr.get("query"),
            top_k=sr.get("top_k", 10),
            search_type=sr.get("search_type", "semantic"),
            similarity_threshold=sr.get("similarity_threshold"),
            enable_query_rewrite=sr.get("enable_query_rewrite", False),
            enable_query_expansion=sr.get("enable_query_expansion", False),
            enable_hyde=sr.get("enable_hyde", False),
            enable_surrounding_chunks=sr.get("enable_surrounding_chunks", False),
            neighboring_chunks_count=sr.get("neighboring_chunks_count", 0),
            metadata_filters=sr.get("metadata_filters"),
            filters_sql=sr.get("filters_sql"),
            alpha=sr.get("alpha"),
            rrf_k=sr.get("rrf_k"),
            freshness_boost=sr.get("freshness_boost"),
            freshness_half_life_days=sr.get("freshness_half_life_days"),
            title_alpha=sr.get("title_alpha"),
            field_alphas=sr.get("field_alphas"),
            rerank=sr.get("rerank"),
            reranker_model=sr.get("reranker_model"),
            kb_filter=[kb.id],
            agent_name=None,
        )

        logger.info(
            f"Search completed for KB '{id}' with query: '{(sr.get('query') or '')[:50]}...' - {result.get('total_results')} results"
        )
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error searching KB '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error searching knowledge base: {str(e)}")


