"""
Application configuration.
Constants are defined BEFORE imports to avoid circular dependencies.
"""

import os
from pathlib import Path
from typing import Any

# Fix OpenMP library conflict that can cause segfaults with FAISS + sentence-transformers
# Set this as early as possible in the application lifecycle
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

# ============ CORE LLM DEFAULTS ============
# Using LiteLLM format for multi-provider support
DEFAULT_AGENT_LLM_MODEL = "openai/gpt-5-mini"  # LiteLLM format for multi-provider support
DEFAULT_AGENT_LLM_TEMPERATURE = 1.0
DEFAULT_AGENT_MAX_TOKENS = 4096  # Safe default that works with most models


# ============ TIMEOUT AND RETRY CONFIGURATIONS ============
DEFAULT_TOOL_TIMEOUT = 300  # 5 minutes
DEFAULT_LLM_TIMEOUT = 300  # 5 minutes
DEFAULT_TOOL_MAX_RETRIES = 3
DEFAULT_TOOL_RETRY_DELAY = 1.0
DEFAULT_TOOL_BACKOFF_FACTOR = 2.0

# ============ TOOL LLM DEFAULTS ============
# Centralized LLM defaults for tools that need LLM access
# When tools need to make LLM calls, they should use these defaults
# This allows changing models/providers globally without updating individual tools
DEFAULT_TOOL_LLM_MODEL = "openai/gpt-4o-mini"  # Fast, cost-effective model for tool operations
DEFAULT_TOOL_LLM_TEMPERATURE = 0.0  # Deterministic by default for consistent tool behavior
DEFAULT_TOOL_MAX_TOKENS = 2048  # Reasonable limit for tool responses

# Export as config dict for easy import in tools
DEFAULT_TOOL_LLM_CONFIG: dict[str, Any] = {
    "model": DEFAULT_TOOL_LLM_MODEL,
    "temperature": DEFAULT_TOOL_LLM_TEMPERATURE,
    "max_tokens": DEFAULT_TOOL_MAX_TOKENS,
}

# ============ ENRICHMENT DEFAULTS ============
# LLM defaults for document/content enrichment and metadata extraction
# Used for categorization, sentiment analysis, and structured metadata extraction
DEFAULT_ENRICHMENT_LLM_MODEL = "openai/gpt-5-mini"  # More capable model for high-quality metadata extraction
DEFAULT_ENRICHMENT_LLM_TEMPERATURE = 1.0
DEFAULT_ENRICHMENT_MAX_TOKENS = 1024

DEFAULT_ENRICHMENT_LLM_CONFIG: dict[str, Any] = {
    "model": DEFAULT_ENRICHMENT_LLM_MODEL,
    "temperature": DEFAULT_ENRICHMENT_LLM_TEMPERATURE,
    "max_tokens": DEFAULT_ENRICHMENT_MAX_TOKENS,
}

# ============ CHAT REASONING DEFAULTS ============
# Backend defaults for reasoning-related chat parameters
DEFAULT_CHAT_INCLUDE_REASONING: bool = False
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
DEFAULT_TITLE_LLM_MODEL = "openai/gpt-5-nano"  # Lightweight model for simple title generation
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
        "vector_db_type": "chroma",
        "collection_name": "playbook_collection",
        "search_type": "hybrid",
        "similarity_threshold": 0.1,
        "top_k": 10,
        "chunk_size": 500,
        "chunk_overlap": 50,
        "enable_reranking": True,
        "enable_query_rewriting": False,
        "enable_contextual_retrieval": False,
        "reranker_model": "ms-marco-TinyBERT-L-2-v2",
        "reranker_top_n": 5,
        "tags": ["playbook", "procedures"],
        "group": "Knowledge Bases",
        "icon": "book-open",
        "icon_variant": "outline",
        "icon_color": "blue",
    },
    {
        "name": "mariana_tek",
        "description": "Comprehensive Mariana Tek product knowledge base for customer support and sales",
        "source_type": "file",
        "source_paths": [
            str(_AGENTFLOW_ROOT / "knowledge_bases/mariana_tek_product_guide.txt"),
        ],
        "vector_db_type": "chroma",
        "collection_name": "mariana_tek_collection",
        "search_type": "hybrid",
        "similarity_threshold": 0.1,
        "top_k": 10,
        "chunk_size": 500,
        "chunk_overlap": 50,
        "enable_reranking": True,
        "enable_query_rewriting": False,
        "enable_contextual_retrieval": False,
        "reranker_model": "ms-marco-TinyBERT-L-2-v2",
        "reranker_top_n": 5,
        "tags": ["mariana_tek", "product", "xplor", "fitness", "software"],
        "group": "Product Knowledge",
        "icon": "building-office",
        "icon_variant": "outline",
        "icon_color": "green",
    },
    # TEMPORARILY COMMENTED OUT: DataRobot API docs KB to save startup time during development
    # Successfully tested - KB builds and enriches correctly with gpt-5-mini
    # Uncomment when needed for production use
    # {
    #     "name": "datarobot_api_docs",
    #     "description": "DataRobot API documentation with enriched metadata - sentiment, GenAI detection, HTTP methods, content categorization",
    #     "source_type": "website",
    #     "source_paths": [
    #         "https://docs.datarobot.com/en/docs/api/index.html",
    #     ],
    #     "vector_db_type": "chroma",
    #     "collection_name": "datarobot_api_collection",
    #     "search_type": "hybrid",
    #     "similarity_threshold": 0.1,
    #     "top_k": 10,
    #     "chunk_size": 1000,
    #     "chunk_overlap": 200,
    #     "enable_reranking": True,
    #     "enable_query_rewriting": False,
    #     "enable_contextual_retrieval": True,
    #     "enable_llm_enrichment": True,
    #     "enrichment_schema": {
    #         "fields": [
    #             {
    #                 "name": "sentiment",
    #                 "type": "sentiment",
    #                 "required": True
    #             },
    #             {
    #                 "name": "contains_genai_llm",
    #                 "type": "boolean",
    #                 "prompt": "Does this content mention GenAI, LLM, AI, machine learning, or artificial intelligence?",
    #                 "required": True
    #             },
    #             {
    #                 "name": "http_method_type",
    #                 "type": "category",
    #                 "categories": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
    #                 "category_mode": "multi",
    #                 "required": True
    #             },
    #             {
    #                 "name": "content_category",
    #                 "type": "category", 
    #                 "categories": ["Getting Started", "User Guide", "API Reference", "Examples", "Troubleshooting"],
    #                 "category_mode": "single",
    #                 "required": True
    #             }
    #         ]
    #     },
    #     "reranker_model": "ms-marco-TinyBERT-L-2-v2",
    #     "reranker_top_n": 5,
    #     "max_crawl_depth": 3,  # Production-grade: crawl up to 3 levels deep
    #     "max_crawl_pages": 100,  # Production-grade: comprehensive documentation coverage
    #     "crawl_delay": 1.5,  # Respectful crawl delay to avoid rate limiting
    #     "tags": ["datarobot", "api", "documentation", "ai", "enriched"],
    #     "group": "API Documentation",
    #     "icon": "globe-alt",
    #     "icon_variant": "outline",
    #     "icon_color": "purple",
    # },
    # TEMPORARILY COMMENTED OUT: Stratas DSR KB to save LLM calls during development
    # Uncomment when needed for production use
    # {
    #     "name": "stratas_dsr",
    #     "description": "Stratas Corp Daily Status Reports (DSRs) for Navy ship contractor work and issue tracking",
    #     "source_type": "file",
    #     "source_paths": [
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_01_USNS_DAHL_20250623.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_02_USNS_KAISER_20250615.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_03_USNS_SALVOR_20250423.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_04_USNS_Pathfinder_20250720.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_05_USNS_BRUCE_HEEZEN_20250530.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_06_USNS_LARAMIE_20250916.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_07_USNS_BRUCE_HEEZEN_20250912.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_08_USNS_ARCTIC_20250430.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_09_USNS_CARL_BRASHEAR_20250927.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_10_USNS_KANAWHA_20250604.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_11_USNS_TRENTON_20250602.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_12_USNS_CHARLTON_20251002.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_13_USNS_WRIGHT_20250629.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_14_USNS_SODERMAN_20250415.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_15_USNS_CHARLTON_20250806.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_16_USNS_SPEARHEAD_20250708.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_17_USNS_TRENTON_20250410.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_18_USNS_WRIGHT_20250817.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_19_USNS_CARSON_CITY_20250914.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_20_USNS_MERCY_20250805.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_21_USNS_EXTENDED_TEST_20251015.docx"),
    #         str(_AGENTFLOW_ROOT / "knowledge_bases/stratas_dsr_22_USNS_COMPREHENSIVE_1_20251020.docx"),
    #     ],
    #     "vector_db_type": "chroma",
    #     "collection_name": "stratas_dsr_collection",
    #     "search_type": "hybrid",
    #     "similarity_threshold": 0.1,
    #     "top_k": 10,
    #     "chunk_size": 500,
    #     "chunk_overlap": 50,
    #     "enable_reranking": True,
    #     "enable_query_rewriting": False,
    #     "enable_contextual_retrieval": False,
    #     "enable_llm_enrichment": True,
    #     "enable_surrounding_chunks": False,
    #     "reranker_model": "ms-marco-TinyBERT-L-2-v2",
    #     "reranker_top_n": 10,
    #     "enrichment_schema": {
    #         "fields": [
    #             {
    #                 "name": "ship_name",
    #                 "type": "extraction",
    #                 "prompt": "Extract the ship name (e.g., 'USNS DAHL', 'USNS KAISER') from this Daily Status Report. Return only the ship name without hull number or additional text.",
    #                 "required": True
    #             },
    #             {
    #                 "name": "hull_number", 
    #                 "type": "extraction",
    #                 "prompt": "Extract the hull number (e.g., 'T-AO-203', 'T-ARC-7') from this Daily Status Report. Return only the hull number designation.",
    #                 "required": False
    #             },
    #             {
    #                 "name": "issue_type",
    #                 "type": "extraction", 
    #                 "prompt": "Extract the issue type from this DSR. Look for terms like 'Hardware', 'Software', 'Configuration', 'Network', 'Authentication', 'Security', 'Integration', 'Performance'. Return only the issue type category.",
    #                 "required": True
    #             },
    #             {
    #                 "name": "system_affected",
    #                 "type": "extraction",
    #                 "prompt": "Extract the primary system or equipment affected from this DSR (e.g., 'GMDSS Console', 'NIPR Workstations', 'SATCOM Terminal', 'Print Server AR2.1/ACGv3'). Return only the system name.",
    #                 "required": True
    #             },
    #             {
    #                 "name": "incident_status",
    #                 "type": "extraction",
    #                 "prompt": "Extract the incident status from this DSR. Look for terms like 'In Progress', 'Resolved', 'Escalated', 'Pending', 'Closed', 'Reopened', 'Monitoring', 'Testing'. Return only the status.",
    #                 "required": True
    #             },
    #             {
    #                 "name": "work_scope",
    #                 "type": "extraction",
    #                 "prompt": "Extract the work scope type from this DSR. Look for terms like 'Install', 'Break-fix', 'Maintenance', 'Configuration', 'Upgrade', 'Assessment', 'Training'. Return only the work scope category.",
    #                 "required": False
    #             },
    #             {
    #                 "name": "technician_assigned",
    #                 "type": "extraction", 
    #                 "prompt": "Extract the name of the assigned technician from this DSR. Look for 'Assigned Technician:' or 'Primary Technician:' fields. Return only the technician's name.",
    #                 "required": False
    #             },
    #             {
    #                 "name": "location",
    #                 "type": "extraction",
    #                 "prompt": "Extract the location or port mentioned in this DSR (e.g., 'Norfolk, VA', 'San Diego, CA', 'Singapore', 'Yokosuka, Japan'). Return only the location name.",
    #                 "required": False
    #             },
    #             {
    #                 "name": "incident_number",
    #                 "type": "extraction",
    #                 "prompt": "Extract the incident ID number from this DSR. Look for patterns like 'INC000007761351' or 'Incident ID: INC...' Return only the incident number.",
    #                 "required": False
    #             },
    #             {
    #                 "name": "priority_level",
    #                 "type": "extraction",
    #                 "prompt": "Extract the priority level if mentioned in this DSR. Look for terms like 'Critical', 'High', 'Medium', 'Low', 'Priority Level:', 'Time Sensitive'. Return only the priority level.",
    #                 "required": False
    #             },
    #             {
    #                 "name": "resolution_approach",
    #                 "type": "category",
    #                 "categories": ["Vendor_Coordination", "Configuration_Change", "Hardware_Replacement", "Software_Update", "Temporary_Workaround", "Training_Provided", "Escalation_Required"],
    #                 "category_mode": "single",
    #                 "required": False
    #             },
    #             {
    #                 "name": "mission_impact",
    #                 "type": "category", 
    #                 "categories": ["No_Impact", "Minimal", "Moderate", "Significant", "Critical"],
    #                 "category_mode": "single",
    #                 "required": False
    #             }
    #         ]
    #     },
    #     "tags": ["stratas", "dsr", "navy", "ships", "contractor", "reports", "incidents"],
    #     "group": "Government Contractor",
    #     "icon": "clipboard-document-list",
    #     "icon_variant": "outline",
    #     "icon_color": "indigo",
    # },
]

# ============ CONSOLIDATED LLM CONFIGURATIONS ============
# Export these for backward compatibility & direct use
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


# ============ IMPORTS ===============
import os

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

# ============ DEFERRED SERVICE CREATION ============
# These will be created by the application factory at startup
llm_service: Any | None = None
call_tracker: Any | None = None
master_agent: Any | None = None

# Export what's needed
__all__ = [
    # Core LLM defaults
    "DEFAULT_AGENT_LLM_CONFIG",
    "DEFAULT_AGENT_LLM_MODEL",
    "DEFAULT_AGENT_LLM_TEMPERATURE",
    "DEFAULT_AGENT_MAX_TOKENS",
    # Chat reasoning defaults
    "DEFAULT_CHAT_INCLUDE_REASONING",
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
