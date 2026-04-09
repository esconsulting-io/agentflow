import os

from flashrank import Ranker, RerankRequest

from framework.knowledge.base import BaseReranker, Document
from framework.logging.enhanced_logger import get_logger
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()


class SentenceTransformerReranker(BaseReranker):
    """
    A reranker that uses a FlashRank cross-encoder model to re-score documents.
    """

    def __init__(self, model_name: str = "ms-marco-TinyBERT-L-2-v2", max_length: int = 512):
        """Initialize the reranker with the specified model."""
        # Use existing cache directory structure
        cache_dir = os.path.join("uploads", ".cache", "flashrank")
        os.makedirs(cache_dir, exist_ok=True)

        logger.info(f"Initializing FlashRank reranker with model: {model_name}")
        logger.debug(f"Models will be cached in: {cache_dir}")

        # Initialize with cache directory to ensure models are downloaded properly
        # FlashRank expects valid model identifiers; fall back to a known working default if needed
        try:
            self.ranker = Ranker(model_name=model_name, max_length=max_length, cache_dir=cache_dir)
        except Exception as e:  # noqa: BLE001 — model init; falls back to smaller model
            logger.warning(
                f"Failed to initialize reranker with '{model_name}': {e}. Falling back to 'ms-marco-TinyBERT-L-2-v2'"
            )
            self.ranker = Ranker(
                model_name="ms-marco-TinyBERT-L-2-v2",
                max_length=max_length,
                cache_dir=cache_dir,
            )

        logger.debug("FlashRank reranker initialized successfully")

    async def _run_in_executor(self, func, *args):
        """Helper to run a synchronous function in a thread pool with timeout."""
        return await run_with_timeout(func, *args, timeout_type="knowledge_reranking")

    async def rerank(self, query: str, documents: list[Document]) -> list[Document]:
        """
        Reranks a list of documents based on a query using FlashRank.
        """
        if not documents:
            return []

        # FlashRank expects a list of dictionaries with id and text
        passages = [{"id": i, "text": doc.content} for i, doc in enumerate(documents)]

        # Create rerank request
        rerank_request = RerankRequest(query=query, passages=passages)

        # Rerank using the synchronous flashrank library in an executor
        # Use a lambda to avoid issues with RerankRequest object serialization
        reranked_results = await self._run_in_executor(lambda: self.ranker.rerank(rerank_request))

        # Reconstruct the list of Document objects in the new, reranked order
        # reranked_results is a list of dictionaries with 'id' field
        reranked_docs = [documents[int(result["id"])] for result in reranked_results]

        return reranked_docs
