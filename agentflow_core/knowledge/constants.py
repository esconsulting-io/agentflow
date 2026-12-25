"""
Constants for the knowledge framework.

This module centralizes magic numbers and configuration defaults used across
the knowledge base system. Values here should match or reference the
config/chunking_defaults.yaml where applicable.
"""

# =============================================================================
# CHUNKING DEFAULTS
# =============================================================================

# Global fallback chunk size in tokens, matching chunking_defaults.yaml's
# global_defaults. User-facing chunk_size is nullable: null/omitted = auto
# (per-document-type YAML sizes); this constant only backs ChunkingConfig's
# model default and the explicit uniform size pinned by system KBs.
DEFAULT_CHUNK_SIZE = 1200

# User-configurable chunk size bounds
MIN_CONFIGURABLE_CHUNK_SIZE = 100
MAX_CONFIGURABLE_CHUNK_SIZE = 10000

# Website source admission, shared by forms and reviewable source definitions.
MIN_KB_CRAWL_DEPTH = 0
MAX_KB_CRAWL_DEPTH = 10
MAX_KB_CRAWL_PAGES = 100

# Maximum context characters for summaries/context windows
DEFAULT_CONTEXT_MAX_CHARS = 320

# =============================================================================
# SEMANTIC CHUNKING BOUNDARY MODEL
# =============================================================================

# Local static embedding model (model2vec, CPU-only, no torch) used ONLY to
# place semantic chunk boundaries — storage/search embeddings remain the KB's
# LiteLLM embedder. Revision-pinned so every environment chunks identically;
# scripts/prefetch_semantic_model.py bakes the snapshot into Docker images.
SEMANTIC_BOUNDARY_MODEL = "minishlab/potion-base-32M"
SEMANTIC_BOUNDARY_MODEL_REVISION = "1e5a03f8eeb2c98b928fbbd846f22f816360919f"
# The ONNX export is unused by model2vec's safetensors loader; skipping it
# roughly halves the snapshot download.
SEMANTIC_BOUNDARY_MODEL_IGNORE_PATTERNS = ("onnx/*",)


# =============================================================================
# SEARCH CONFIGURATION
# =============================================================================

# When reranker is enabled, expand search results by this factor before reranking
RERANKER_EXPANSION_FACTOR = 3
