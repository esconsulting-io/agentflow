import asyncio
from typing import List
from flashrank import Ranker
from framework.knowledge.base import BaseReranker, Document

class SentenceTransformerReranker(BaseReranker):
    """
    A reranker that uses a FlashRank cross-encoder model to re-score documents.
    """
    def __init__(self, model_name: str = "ms-marco-MiniLM-L-6-v2"):
        self.ranker = Ranker(model_name=model_name)

    async def _run_in_executor(self, func, *args):
        """Helper to run a synchronous function in a thread pool."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, func, *args)

    async def rerank(self, query: str, documents: List[Document]) -> List[Document]:
        """
        Reranks a list of documents based on a query using FlashRank.
        """
        if not documents:
            return []
            
        # FlashRank expects a list of dictionaries with id and text
        passages = [{"id": doc.id, "text": doc.content} for doc in documents]
        
        # Rerank using the synchronous flashrank library in an executor
        reranked_passages = await self._run_in_executor(
            self.ranker.rerank, query=query, passages=passages
        )

        # Create a map of original documents by their ID for easy lookup
        doc_map = {doc.id: doc for doc in documents}
        
        # Reconstruct the list of Document objects in the new, reranked order
        reranked_docs = [doc_map[p["id"]] for p in reranked_passages]
        
        return reranked_docs 