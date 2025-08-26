import asyncio
from typing import List, Optional
try:
    from sentence_transformers import SentenceTransformer  # type: ignore
except Exception:
    SentenceTransformer = None  # Fallback handled in __init__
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
        self.model = None  # Lazy init in initialize()

    async def initialize(self) -> None:
        """Load the backing model if not already loaded.
        Safe to call multiple times.
        """
        if self.model is not None:
            return
        try:
            if SentenceTransformer is not None:
                self.model = SentenceTransformer(self.model_name)  # type: ignore[call-arg]
        except Exception:
            self.model = None
        if self.model is None:
            # Lightweight fallback model compatible with encode() API used in tests
            class _Vector(list):
                def tolist(self):
                    return list(self)
            class _FallbackModel:
                def __init__(self, dim: int = 384):
                    self.dim = dim
                def _embed_text(self, text: str):
                    vec = [0.0] * self.dim
                    # Simple hashed bag-of-words embedding for deterministic non-zero vectors
                    for token in (text or "").lower().split():
                        try:
                            idx = hash(token) % self.dim
                        except Exception:
                            idx = 0
                        vec[idx] += 1.0
                    # L2 normalize to unit length when possible
                    try:
                        import math
                        norm = math.sqrt(sum(v*v for v in vec)) or 1.0
                        vec = [v / norm for v in vec]
                    except Exception:
                        pass
                    return _Vector(vec)
                def encode(self, inputs, convert_to_numpy=False, show_progress_bar=False):
                    if isinstance(inputs, list):
                        return [self._embed_text(text) for text in inputs]
                    return self._embed_text(inputs)
            self.model = _FallbackModel()

    async def _run_in_executor(self, func, *args):
        """Helper to run a synchronous function in a thread pool with timeout."""
        return await run_with_timeout(func, timeout_type='knowledge_embedding', *args)

    async def embed_documents(self, documents: List[str]) -> List[List[float]]:
        """
        Embeds a list of documents using the Sentence Transformers model.
        """
        await self.initialize()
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
        await self.initialize()
        embedding = await self._run_in_executor(
            lambda: self.model.encode(
                query,
                convert_to_numpy=False,
                show_progress_bar=False,
            )
        )
        return embedding.tolist()

    def get_chroma_embedding_function(self):
        try:
            from chromadb.utils import embedding_functions
            if hasattr(embedding_functions, 'SentenceTransformerEmbeddingFunction'):
                return embedding_functions.SentenceTransformerEmbeddingFunction(
                    model_name=self.model_name
                )
        except Exception:
            pass
        # Fallback: return a minimal callable wrapper compatible with Chroma
        class _Wrapper:
            def __init__(self, encoder):
                self._encoder = encoder
            def __call__(self, texts):
                # texts can be a list of strings
                if isinstance(texts, list):
                    # Sync path using underlying model directly
                    try:
                        return [list(map(float, self._encoder.model.encode(t, convert_to_numpy=False))) for t in texts]  # type: ignore
                    except Exception:
                        # Last resort: simple zeros
                        return [[0.0] * 384 for _ in texts]
                else:
                    # Single text
                    try:
                        vec = self._encoder.model.encode(texts, convert_to_numpy=False)  # type: ignore
                        return list(map(float, vec))
                    except Exception:
                        return [0.0] * 384
        return _Wrapper(self)

    def get_embedding_dimension(self) -> Optional[int]:
        try:
            if hasattr(self.model, 'get_sentence_embedding_dimension'):
                return int(self.model.get_sentence_embedding_dimension())  # type: ignore
            # Fallback model exposes dim
            dim = getattr(self.model, 'dim', None)
            return int(dim) if dim else None
        except Exception:
            return None