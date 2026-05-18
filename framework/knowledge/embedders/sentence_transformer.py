# Fix OpenMP library conflict that can cause segfaults when using FAISS + sentence-transformers
# This must be set before importing torch-based libraries

# Ensure env defaults are applied from the centralized config module.
# `config.settings` sets KMP_DUPLICATE_LIB_OK before any torch-based imports.
import hashlib
import math
import os
import threading

from config import settings as _settings  # noqa: F401

try:
    from sentence_transformers import SentenceTransformer  # type: ignore
except ImportError:
    SentenceTransformer = None  # Re-raised loudly in initialize() unless the test flag is set.

from framework.knowledge.base import BaseEmbedder
from framework.logging.enhanced_logger import get_logger
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()

_MODEL_CACHE = {}
_MODEL_CACHE_LOCK = threading.Lock()

# A KB indexed/searched with these vectors returns meaningless results, so the
# hash-based stand-in is gated behind an explicit opt-in for tests that cannot
# download the real model. Production must fail loud instead.
_FAKE_EMBEDDINGS_FLAG = "AGENTFLOW_ALLOW_FAKE_EMBEDDINGS"
_TRUTHY_ENV_VALUES = {"1", "true", "yes", "on"}


class _FakeVector(list):
    def tolist(self):
        return list(self)


class _FakeEmbeddingModel:
    """Deterministic hash-based stand-in matching the ``encode()`` API. Only
    used when ``_FAKE_EMBEDDINGS_FLAG`` is set; produces meaningless vectors.
    """

    def __init__(self, dim: int = 384):
        self.dim = dim

    def _embed_text(self, text: str) -> "_FakeVector":
        vec = [0.0] * self.dim
        for token in (text or "").lower().split():
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            idx = int.from_bytes(digest, "big") % self.dim
            vec[idx] += 1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return _FakeVector(v / norm for v in vec)

    def encode(self, inputs, **_kwargs):
        # Accepts the same ``convert_to_numpy``/``show_progress_bar`` kwargs the
        # callers pass to the real model; the hashed output ignores them.
        if isinstance(inputs, list):
            return [self._embed_text(text) for text in inputs]
        return self._embed_text(inputs)

    def get_sentence_embedding_dimension(self) -> int:
        return self.dim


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
        except (ImportError, AttributeError):
            pass
        self.model_name = model_name  # Store model name for identification
        self.model = None  # Lazy init in initialize()

    async def initialize(self) -> None:
        """Load the backing model if not already loaded.
        Safe to call multiple times.
        """
        if self.model is not None:
            return

        # Thread-safe cache check
        with _MODEL_CACHE_LOCK:
            if self.model_name in _MODEL_CACHE:
                self.model = _MODEL_CACHE[self.model_name]
                return

        try:
            if SentenceTransformer is None:
                raise RuntimeError("sentence-transformers is not installed")
            # Load model (this is the slow part on first use)
            self.model = SentenceTransformer(self.model_name)  # type: ignore[call-arg]
        except Exception as exc:  # noqa: BLE001 — model loading can fail in various ways
            if os.getenv(_FAKE_EMBEDDINGS_FLAG, "").strip().lower() not in _TRUTHY_ENV_VALUES:
                raise RuntimeError(
                    f"Failed to load SentenceTransformer model '{self.model_name}'. A knowledge base "
                    f"cannot index or search with fake embeddings. Set {_FAKE_EMBEDDINGS_FLAG}=true only "
                    f"in tests that intentionally run without the real model."
                ) from exc
            logger.warning(
                "Using fake hash-based embeddings for '%s' because %s is set — results are meaningless.",
                self.model_name,
                _FAKE_EMBEDDINGS_FLAG,
            )
            self.model = _FakeEmbeddingModel()

        # Cache it globally with thread safety
        with _MODEL_CACHE_LOCK:
            _MODEL_CACHE[self.model_name] = self.model

    async def _run_in_executor(self, func, *args):
        """Helper to run a synchronous function in a thread pool with timeout."""
        return await run_with_timeout(func, *args, timeout_type="knowledge_embedding")

    async def embed_documents(self, documents: list[str]) -> list[list[float]]:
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

    async def embed_query(self, query: str) -> list[float]:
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

    def get_embedding_dimension(self) -> int | None:
        try:
            return int(self.model.get_sentence_embedding_dimension())  # type: ignore[union-attr]
        except (AttributeError, TypeError, ValueError):
            return None
