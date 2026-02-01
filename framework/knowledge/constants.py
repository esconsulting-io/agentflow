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

# Maximum context characters for summaries/context windows
DEFAULT_CONTEXT_MAX_CHARS = 320

# Minimum chunk size (chunks smaller than this may be merged)
DEFAULT_MIN_CHUNK_SIZE = 100

# Maximum chunk size limit
DEFAULT_MAX_CHUNK_SIZE = 2000

# Maximum tokens per chunk
DEFAULT_MAX_TOKENS_PER_CHUNK = 1500

# Semantic similarity threshold for semantic chunking
DEFAULT_SEMANTIC_SIMILARITY_THRESHOLD = 0.76

# Default embedding dimension (for sentence-transformers all-MiniLM-L6-v2)
DEFAULT_EMBEDDING_DIMENSION = 384


# =============================================================================
# SEARCH CONFIGURATION
# =============================================================================

# When reranker is enabled, expand search results by this factor before reranking
RERANKER_EXPANSION_FACTOR = 3

# Default RRF (Reciprocal Rank Fusion) k parameter
DEFAULT_RRF_K = 60

# Maximum text length for MMR embedding (characters)
MMR_MAX_TEXT_LENGTH = 10000

# Maximum concurrent searches
DEFAULT_MAX_CONCURRENT_SEARCHES = 5

# Default search timeout in seconds
DEFAULT_SEARCH_TIMEOUT_SECONDS = 30.0


# =============================================================================
# ALPHA WEIGHTS FOR MULTI-VECTOR SEARCH
# =============================================================================

# Default alpha weight for title matching
DEFAULT_TITLE_ALPHA = 0.1

# Default alpha weights for additional fields
DEFAULT_FIELD_ALPHAS = {
    "summary": 0.05,
    "description": 0.05,
}


# =============================================================================
# STORAGE DEFAULTS
# =============================================================================

# Default S3 bucket (should be overridden via environment)
DEFAULT_S3_BUCKET = "syncly-dev-syncly-pipeline"


# =============================================================================
# SEMANTIC CHUNKER CONFIGURATION
# =============================================================================

# Minimum split size for recursive splitting
SEMANTIC_MIN_SPLIT_SIZE = 100

# Maximum recursion depth for splitting
SEMANTIC_MAX_SPLIT_DEPTH = 5
