# pyright: reportOptionalIterable=false
"""
LiteLLM Reranker - Multi-provider reranking via LiteLLM

Supports multiple reranking providers:
- Cohere: cohere/rerank-english-v3.0
- Together AI: together_ai/rerank models
- Azure AI: azure_ai rerank models
- NVIDIA: hosted via infinity
- LiteLLM Proxy: Custom deployments

Replaces the no-op reranker with actual learned reranking.
"""

import litellm

from framework.context.tool_context import get_tenant_id
from framework.knowledge.base import BaseReranker, Document
from framework.llm.litellm_service import check_and_reserve_tenant_capacity
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class LiteLLMReranker(BaseReranker):
    """
    Reranker using LiteLLM's multi-provider rerank API.

    Usage:
        reranker = LiteLLMReranker(model="cohere/rerank-english-v3.0")

        reranked = await reranker.rerank(
            query="machine learning",
            documents=search_results,
            top_n=10
        )
    """

    def __init__(
        self,
        model: str = "cohere/rerank-english-v3.0",
        top_n: int = 10,
        return_documents: bool = True,
    ):
        """
        Initialize LiteLLM reranker.

        Args:
            model: LiteLLM rerank model identifier
            top_n: Number of top results to return after reranking
            return_documents: Whether to return full documents or just scores
        """
        self.model = model
        self.top_n = top_n
        self.return_documents = return_documents

        # Extract provider for custom_llm_provider parameter
        self.provider = None
        if "cohere" in model:
            self.provider = "cohere"
        elif "together" in model:
            self.provider = "together_ai"
        elif "azure" in model:
            self.provider = "azure_ai"

        logger.debug(f"LiteLLMReranker initialized with model: {model}")

    async def rerank(
        self,
        query: str,
        documents: list[Document],
        top_n: int | None = None,
    ) -> list[Document]:
        """
        Rerank documents using LiteLLM rerank API.

        Args:
            query: Query text to rerank against
            documents: List of Document objects to rerank
            top_n: Override default top_n

        Returns:
            Reranked documents (top_n best matches)
        """
        await check_and_reserve_tenant_capacity(get_tenant_id())

        if not documents:
            return []

        top_n = top_n or self.top_n

        try:
            # Prepare documents for reranking
            # LiteLLM rerank accepts either strings or dicts with "text" key
            doc_texts = [doc.content for doc in documents]

            from framework.services.tenant_llm_service import resolve_tenant_api_key, resolve_tenant_model

            tenant_id = get_tenant_id()
            resolved_model = await resolve_tenant_model(tenant_id, self.model, use_case="rerank")

            rerank_kwargs: dict = {
                "model": resolved_model.model,
                "query": query,
                "documents": doc_texts,
                "top_n": top_n,
                "custom_llm_provider": resolved_model.model.split("/", 1)[0],
                "return_documents": self.return_documents,
            }

            api_key = await resolve_tenant_api_key(tenant_id, resolved_model.model)
            if api_key:
                rerank_kwargs["api_key"] = api_key

            response = await litellm.arerank(**rerank_kwargs)

            # Map reranked results back to original documents
            reranked_docs = []

            for result in response.results:
                # Handle both object and dict responses
                if isinstance(result, dict):
                    index = result.get("index")
                    relevance_score = result.get("relevance_score")
                else:
                    index = result.index
                    relevance_score = result.relevance_score

                # result.index points to original document position
                original_doc = documents[index]

                # Update score in metadata (metadata is now always a dict)
                if isinstance(original_doc.metadata, dict):
                    original_doc.metadata["rerank_score"] = relevance_score
                    original_doc.metadata["rerank_index"] = index

                reranked_docs.append(original_doc)

            logger.info(f"Reranked {len(documents)} → {len(reranked_docs)} documents using {self.model}")

            return reranked_docs

        except RuntimeError:
            raise  # BYOK / budget errors must reach the caller
        except Exception as e:  # noqa: BLE001 — reranking is optional; degrade to unreranked results on API failure
            logger.error(f"LiteLLM reranking failed, returning unreranked results: {e}", exc_info=True)
            return documents[:top_n]


__all__ = ["LiteLLMReranker"]
