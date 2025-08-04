import asyncio
from typing import List
from sentence_transformers import SentenceTransformer
from framework.knowledge.base import BaseEmbedder
from framework.utils.timeout_utils import run_with_timeout

class SentenceTransformerEmbedder(BaseEmbedder):
    """
    An embedder that uses a Sentence Transformers model to create embeddings.
    """
    def __init__(self, model_name: str = "all-MiniLM-L6-v2"):
        # Mitigate potential segmentation faults on some systems by limiting torch threads.
        try:
            import torch
            torch.set_num_threads(1)
            torch.set_num_interop_threads(1)
        except Exception:
            # If torch is not available or these functions are unsupported, silently continue.
            pass
        self.model_name = model_name  # Store model name for ChromaDB compatibility
        self.model = SentenceTransformer(model_name)

    async def _run_in_executor(self, func, *args):
        """Helper to run a synchronous function in a thread pool with timeout."""
        return await run_with_timeout(func, timeout_type='knowledge_embedding', *args)

    async def embed_documents(self, documents: List[str]) -> List[List[float]]:
        """
        Embeds a list of documents using the Sentence Transformers model.
        """
        embeddings = await self._run_in_executor(
            lambda: self.model.encode(
                documents,
                convert_to_numpy=False,
                show_progress_bar=False,
            )
        )
        return [embedding.tolist() for embedding in embeddings]

    async def embed_query(self, query: str) -> List[float]:
        """
        Embeds a single query using the Sentence Transformers model.
        """
        embedding = await self._run_in_executor(
            lambda: self.model.encode(
                query,
                convert_to_numpy=False,
                show_progress_bar=False,
            )
        )
        return embedding.tolist()

    def get_chroma_embedding_function(self):
        from chromadb.utils import embedding_functions
        return embedding_functions.SentenceTransformerEmbeddingFunction(
            model_name=self.model_name
        ) 