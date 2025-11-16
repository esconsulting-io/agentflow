"""
Application configuration.
Constants are defined BEFORE imports to avoid circular dependencies.
"""

import os
from pathlib import Path
from typing import Any

# Set this as early as possible in the application lifecycle
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

# ============ CORE LLM DEFAULTS ============
# Using LiteLLM format for multi-provider support
DEFAULT_AGENT_LLM_MODEL = "openai/gpt-5.1"
DEFAULT_AGENT_LLM_TEMPERATURE = 1.0
DEFAULT_AGENT_MAX_TOKENS = 20480


# ============ TIMEOUT AND RETRY CONFIGURATIONS ============
DEFAULT_TOOL_TIMEOUT = 300  # 5 minutes
DEFAULT_LLM_TIMEOUT = 300  # 5 minutes
DEFAULT_TOOL_MAX_RETRIES = 3
DEFAULT_TOOL_RETRY_DELAY = 1.0
DEFAULT_TOOL_BACKOFF_FACTOR = 2.0

# ============ LITELLM BUDGET PROTECTION ============
# Prevents runaway costs from infinite loops or excessive usage
LITELLM_MAX_BUDGET = 100.0  # Max $100 per month
LITELLM_BUDGET_DURATION = "30d"  # 30 day budget window

# ============ TOOL LLM DEFAULTS ============
# Centralized LLM defaults for tools that need LLM access
# When tools need to make LLM calls, they should use these defaults
# This allows changing models/providers globally without updating individual tools
DEFAULT_TOOL_LLM_MODEL = "openai/gpt-5-nano"
DEFAULT_TOOL_LLM_TEMPERATURE = 0.0  # Deterministic by default for consistent tool behavior
DEFAULT_TOOL_MAX_TOKENS = 20480

# Export as config dict for easy import in tools
DEFAULT_TOOL_LLM_CONFIG: dict[str, Any] = {
    "model": DEFAULT_TOOL_LLM_MODEL,
    "temperature": DEFAULT_TOOL_LLM_TEMPERATURE,
    "max_tokens": DEFAULT_TOOL_MAX_TOKENS,
}

# ============ ENRICHMENT DEFAULTS ============
# LLM defaults for document/content enrichment and metadata extraction
# Used for categorization, sentiment analysis, and structured metadata extraction
DEFAULT_ENRICHMENT_LLM_MODEL = "openai/gpt-5-nano"
DEFAULT_ENRICHMENT_LLM_TEMPERATURE = 1.0
DEFAULT_ENRICHMENT_MAX_TOKENS = 1024

DEFAULT_ENRICHMENT_LLM_CONFIG: dict[str, Any] = {
    "model": DEFAULT_ENRICHMENT_LLM_MODEL,
    "temperature": DEFAULT_ENRICHMENT_LLM_TEMPERATURE,
    "max_tokens": DEFAULT_ENRICHMENT_MAX_TOKENS,
}

# ============ AUTOCOMPLETE DEFAULTS ============
# LLM defaults for chat input auto-completion
# Provides AI-powered inline suggestions as users type
DEFAULT_AUTOCOMPLETE_LLM_MODEL = "openai/gpt-5-nano"
DEFAULT_AUTOCOMPLETE_LLM_TEMPERATURE = 0.7  # Creative but controlled suggestions
DEFAULT_AUTOCOMPLETE_MAX_TOKENS = 20  # Short phrase completions only

DEFAULT_AUTOCOMPLETE_LLM_CONFIG: dict[str, Any] = {
    "model": DEFAULT_AUTOCOMPLETE_LLM_MODEL,
    "temperature": DEFAULT_AUTOCOMPLETE_LLM_TEMPERATURE,
    "max_tokens": DEFAULT_AUTOCOMPLETE_MAX_TOKENS,
}

# ============ KNOWLEDGE BASE / RAG DEFAULTS ============

# ============ API KEYS FOR RAG FEATURES ============
# Optional API keys for enhanced RAG capabilities via LiteLLM
# All are optional - system works without them using local models
#
# API Keys Note:
# API keys are read from .env file via load_dotenv() at the end of this file
# Required environment variables for RAG providers:
#   - COHERE_API_KEY: For Cohere reranking and embeddings
#   - OPENAI_API_KEY: Already defined globally, also used for OpenAI embeddings

# Embedding provider configuration (via LiteLLM for multi-provider support)
# Options:
#   - "local" (default): SentenceTransformers, no API key, 384 dims, symmetric
#   - "openai": text-embedding-3-small, requires OPENAI_API_KEY, 1536 dims, symmetric
#   - "cohere": embed-english-v3.0, requires COHERE_API_KEY, 1024 dims, asymmetric

# Override with EMBEDDING_PROVIDER env var
DEFAULT_EMBEDDING_PROVIDER = "local"
DEFAULT_EMBEDDING_MODEL = None

# Reranker provider configuration (via LiteLLM)
# Options:
#   - None (default): Reranking disabled
#   - "cohere": rerank-english-v3.0, requires COHERE_API_KEY, +20-30% relevance

# Override with RERANKER_PROVIDER env var
DEFAULT_RERANKER_PROVIDER = None
DEFAULT_RERANKER_MODEL = None

# Chunk context generation (Anthropic-style contextual retrieval)
# Generates short context for each chunk to improve retrieval accuracy
# Options:
#   - None (default): No chunk context generation
#   - "gpt-4o-mini": Fast, cost-effective context generation
#   - "gpt-5-mini": Higher quality context generation
DEFAULT_CHUNK_CONTEXT_MODEL = None  # Disabled by default (costs API calls)

# Semantic caching configuration
# Enable to cache similar queries/embeddings/rerank calls (reduces cost + latency)
DEFAULT_ENABLE_SEMANTIC_CACHE = True

# ============ CHAT REASONING DEFAULTS ============
# Backend defaults for reasoning-related chat parameters
DEFAULT_CHAT_REASONING_EFFORT: str | None = (
    "minimal"  # OpenAI supports minimal; other providers map to "low" via LiteLLM
)

# ============ AGENT EXECUTION DEFAULTS ============
DEFAULT_MAX_TURNS = 10
DEFAULT_ENABLE_RETRIEVAL = False
DEFAULT_ENABLE_PLANNING = False
DEFAULT_ENABLE_REFLECTION = False

# ============ CAPABILITY-SPECIFIC CONFIGURATIONS ============

# Reflection Configuration
DEFAULT_REFLECTION_LLM_MODEL = "openai/gpt-5-mini"
DEFAULT_REFLECTION_LLM_TEMPERATURE = 0.0
DEFAULT_REFLECTION_MAX_TOKENS = 1024
DEFAULT_MAX_REFLECTION_ATTEMPTS = 1

# Planning Configuration
DEFAULT_PLANNING_LLM_MODEL = "openai/gpt-5-mini"
DEFAULT_PLANNING_LLM_TEMPERATURE = 0.5
DEFAULT_PLANNING_MAX_TOKENS = 768


# Title Generation Configuration
DEFAULT_TITLE_LLM_MODEL = "openai/gpt-5-nano"
DEFAULT_TITLE_LLM_TEMPERATURE = 0.3  # Slightly creative but focused
DEFAULT_TITLE_MAX_TOKENS = 100  # Short titles only

# ============ RECOMMENDER DEFAULTS ============
# Lightweight evaluator to pick the best among multiple candidate responses
DEFAULT_RECOMMENDER_LLM_MODEL = DEFAULT_REFLECTION_LLM_MODEL
DEFAULT_RECOMMENDER_LLM_TEMPERATURE = 0.0
DEFAULT_RECOMMENDER_MAX_TOKENS = 512
DEFAULT_RECOMMENDER_SYSTEM_PROMPT = (
    "You are an impartial evaluator. Given the user's input and several candidate answers, "
    "select the single best answer based on correctness, completeness, clarity, and helpfulness. "
    "Prefer concise, accurate answers that directly address the question. "
    'Output strictly in JSON with the following schema: {"index": number, "reason": string}. '
    "The index must be the zero-based index of the best candidate."
)

# ============ RETRIEVAL DEFAULTS ============
DEFAULT_RETRIEVAL_TOP_K = 10
DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD = 0.1
DEFAULT_RETRIEVAL_SEARCH_TYPE = "hybrid"
DEFAULT_RETRIEVAL_CONTEXT_WINDOW = 1024
DEFAULT_RETRIEVAL_LLM_MODEL = DEFAULT_AGENT_LLM_MODEL
DEFAULT_RETRIEVAL_LLM_TEMPERATURE = DEFAULT_AGENT_LLM_TEMPERATURE

# ============ RESEARCH TOOL CONFIGURATION ============
DEFAULT_RESEARCH_MAX_ITERATIONS = 2
DEFAULT_RESEARCH_QUALITY_THRESHOLD = 0.8
DEFAULT_RESEARCH_SOURCES_PER_ITERATION = 3

# Research Phase LLM Configurations
DEFAULT_RESEARCH_PLANNING_LLM_CONFIG: dict[str, Any] = {
    "model": DEFAULT_PLANNING_LLM_MODEL,
    "temperature": 0.5,  # Creative for diverse search strategies
}


DEFAULT_RESEARCH_REFLECTION_LLM_CONFIG: dict[str, Any] = {
    "model": DEFAULT_REFLECTION_LLM_MODEL,
    "temperature": 0.1,  # Conservative for evaluation
}

DEFAULT_RESEARCH_SYNTHESIS_LLM_CONFIG: dict[str, Any] = {
    "model": DEFAULT_AGENT_LLM_MODEL,
    "temperature": 0.2,  # Balanced for synthesis
}

# ============ MASTER AGENT ============
MASTER_AGENT_NAME = "MainAgent"

# ============ GLOBAL KNOWLEDGE BASE CONFIGURATIONS ============

# Resolve absolute paths relative to the agentflow package root
_AGENTFLOW_ROOT = Path(__file__).resolve().parent.parent

GLOBAL_KNOWLEDGE_BASES: list[dict[str, Any]] = [
    {
        "name": "playbook",
        "description": "Company playbook and procedures knowledge base",
        "source_type": "file",
        "source_paths": [
            str(_AGENTFLOW_ROOT / "knowledge_bases/customer_success_playbook.txt"),
        ],
        "vector_db_type": "pgvector",
        "chunk_size": 512,
        "overlap_percentage": 10,
        "chunking_strategy": "semantic",
        "tags": ["playbook", "procedures"],
        "group": "Knowledge Bases",
        "icon": "book-open",
        "icon_variant": "outline",
        "icon_color": "blue",
        "animation_type": "none",
    },
    {
        "name": "mariana_tek",
        "description": "Comprehensive Mariana Tek product knowledge base for customer support and sales",
        "source_type": "file",
        "source_paths": [
            str(_AGENTFLOW_ROOT / "knowledge_bases/mariana_tek_product_guide.txt"),
        ],
        "vector_db_type": "pgvector",
        "chunk_size": 512,
        "overlap_percentage": 10,
        "chunking_strategy": "semantic",
        "tags": ["mariana_tek", "product", "xplor", "fitness", "software"],
        "group": "Product Knowledge",
        "icon": "building-office",
        "icon_variant": "outline",
        "icon_color": "green",
        "animation_type": "none",
    }
]

# ============ LLM CONFIGURATIONS ============
# Export these for direct use
DEFAULT_AGENT_LLM_CONFIG: dict[str, Any] = {
    "model": DEFAULT_AGENT_LLM_MODEL,
    "temperature": DEFAULT_AGENT_LLM_TEMPERATURE,
    "max_tokens": DEFAULT_AGENT_MAX_TOKENS,
}

DEFAULT_REFLECTION_LLM_CONFIG: dict[str, Any] = {
    "model": DEFAULT_REFLECTION_LLM_MODEL,
    "temperature": DEFAULT_REFLECTION_LLM_TEMPERATURE,
    "max_tokens": DEFAULT_REFLECTION_MAX_TOKENS,
}

DEFAULT_PLANNING_LLM_CONFIG: dict[str, Any] = {
    "model": DEFAULT_PLANNING_LLM_MODEL,
    "temperature": DEFAULT_PLANNING_LLM_TEMPERATURE,
    "max_tokens": DEFAULT_PLANNING_MAX_TOKENS,
}


# Retrieval may need LLM settings for query rewriting/reranking; default to agent model unless overridden
DEFAULT_RETRIEVAL_LLM_CONFIG: dict[str, Any] = {
    "model": DEFAULT_RETRIEVAL_LLM_MODEL,
    "temperature": DEFAULT_RETRIEVAL_LLM_TEMPERATURE,
}


from pydantic_settings import BaseSettings, SettingsConfigDict

# Set tokenizers parallelism before any imports that might use tokenizers
# This prevents the warning about forking after parallelism has been used
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

# Load .env file explicitly
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass  # dotenv not available, continue without it

# Only import logger AFTER constants are defined
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


# ============ SETTINGS ============
class Settings(BaseSettings):
    """Environment-based settings that can override defaults."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # API Keys
    OPENAI_API_KEY: str | None = None
    OPENWEATHER_API_KEY: str | None = None
    COHERE_API_KEY: str | None = None

    # Auth0 Configuration (for multi-tenant settings)
    AUTH0_DOMAIN: str | None = None
    AUTH0_AUDIENCE: str | None = None
    AUTH0_ISSUER: str | None = None
    AUTH0_ALGORITHMS: list[str] = ["RS256"]

    # Logging
    LOG_LEVEL: str = "INFO"

    # These use the constants as defaults but can be overridden by env vars
    # For LLM configs, individual components are defined above and used to build the dicts.
    # The dicts (DEFAULT_AGENT_LLM_CONFIG etc.) are the true source of default LLM params.
    MASTER_AGENT_NAME: str = MASTER_AGENT_NAME


# Create settings instance
try:
    settings = Settings()  # type: ignore
    logger.info("Settings loaded successfully")
except Exception as e:
    logger.critical(f"Failed to load settings: {e}")
    settings = None  # type: ignore

# Export what's needed
__all__ = [
    # Core LLM defaults
    "DEFAULT_AGENT_LLM_CONFIG",
    "DEFAULT_AGENT_LLM_MODEL",
    "DEFAULT_AGENT_LLM_TEMPERATURE",
    "DEFAULT_AGENT_MAX_TOKENS",
    # Chat reasoning defaults
    "DEFAULT_CHAT_REASONING_EFFORT",
    # Capability configurations
    "DEFAULT_REFLECTION_LLM_CONFIG",
    "DEFAULT_PLANNING_LLM_CONFIG",
    "DEFAULT_ENABLE_PLANNING",
    "DEFAULT_ENABLE_REFLECTION",
    "DEFAULT_ENABLE_RETRIEVAL",
    "DEFAULT_MAX_REFLECTION_ATTEMPTS",
    "DEFAULT_MAX_TURNS",
    # Retrieval configuration
    "DEFAULT_RETRIEVAL_TOP_K",
    "DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD",
    "DEFAULT_RETRIEVAL_SEARCH_TYPE",
    "DEFAULT_RETRIEVAL_CONTEXT_WINDOW",
    "DEFAULT_RETRIEVAL_LLM_CONFIG",
    # Timeout and retry configurations
    "DEFAULT_TOOL_TIMEOUT",
    "DEFAULT_LLM_TIMEOUT",
    "DEFAULT_TOOL_MAX_RETRIES",
    "DEFAULT_TOOL_RETRY_DELAY",
    "DEFAULT_TOOL_BACKOFF_FACTOR",
    # Tool LLM defaults
    "DEFAULT_TOOL_LLM_MODEL",
    "DEFAULT_TOOL_LLM_TEMPERATURE",
    "DEFAULT_TOOL_MAX_TOKENS",
    "DEFAULT_TOOL_LLM_CONFIG",
    # Enrichment defaults
    "DEFAULT_ENRICHMENT_LLM_MODEL",
    "DEFAULT_ENRICHMENT_LLM_TEMPERATURE",
    "DEFAULT_ENRICHMENT_MAX_TOKENS",
    "DEFAULT_ENRICHMENT_LLM_CONFIG",
    # Research tool configuration
    "DEFAULT_RESEARCH_MAX_ITERATIONS",
    "DEFAULT_RESEARCH_QUALITY_THRESHOLD",
    "DEFAULT_RESEARCH_SOURCES_PER_ITERATION",
    "DEFAULT_RESEARCH_PLANNING_LLM_CONFIG",
    "DEFAULT_RESEARCH_REFLECTION_LLM_CONFIG",
    "DEFAULT_RESEARCH_SYNTHESIS_LLM_CONFIG",
    # Master agent and knowledge bases
    "MASTER_AGENT_NAME",
    "GLOBAL_KNOWLEDGE_BASES",
    # Settings instance
    "settings",
]
