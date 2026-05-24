"""
Constants for the knowledge framework.

This module centralizes magic numbers and configuration defaults used across
the knowledge base system. Values here should match or reference the
config/chunking_defaults.yaml where applicable.
"""

# =============================================================================
# CHUNKING DEFAULTS
# =============================================================================

# Default chunk size in tokens
DEFAULT_CHUNK_SIZE = 1200

# User-configurable chunk size bounds
MIN_CONFIGURABLE_CHUNK_SIZE = 100
MAX_CONFIGURABLE_CHUNK_SIZE = 10000

# Maximum context characters for summaries/context windows
DEFAULT_CONTEXT_MAX_CHARS = 320

# Default embedding dimension (OpenAI text-embedding-3-small native)
DEFAULT_EMBEDDING_DIMENSION = 1536


# =============================================================================
# SEARCH CONFIGURATION
# =============================================================================

# When reranker is enabled, expand search results by this factor before reranking
RERANKER_EXPANSION_FACTOR = 3
