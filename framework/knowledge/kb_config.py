"""
KBConfig - Configuration dataclass for KnowledgeBase.

This module extracts the configuration parameters from KnowledgeBase
into an immutable dataclass for better organization and type safety.
"""

from dataclasses import dataclass, field
from typing import Any

from framework.knowledge.constants import DEFAULT_CHUNK_SIZE


@dataclass
class KBConfig:
    """
    Immutable configuration for a KnowledgeBase.

    This dataclass contains all the configuration parameters for creating
    a KnowledgeBase. By using a config object instead of 40+ parameters,
    we get:
    - Better IDE support and type checking
    - Easier serialization/deserialization
    - Clear separation of config vs runtime state
    - Simpler KnowledgeBase.__init__

    Example:
        config = KBConfig(
            name="My KB",
            description="A knowledge base for my documents",
            source_type="file",
            chunk_size=1000,
        )
        kb = KnowledgeBase(config)
    """

    # Required fields
    name: str
    description: str

    # Source configuration
    source_paths: list[str] = field(default_factory=list)
    source_type: str = "file"

    # Ownership / Tenant
    is_public: bool = False
    created_by_user_id: str | None = None  # Auth0 user ID
    tenant: str | None = None  # Tenant name for S3 bucket scoping

    # UI metadata
    tags: list[str] = field(default_factory=list)
    group: str = "Knowledge Bases"
    icon: str = "circle-stack"
    icon_variant: str = "outline"
    icon_color: str = "blue"
    animation_type: str = "none"

    # Chunking configuration
    chunk_size: int = DEFAULT_CHUNK_SIZE
    overlap_percentage: float = 0.15
    chunking_strategy: str | None = None

    # Vector database configuration
    vector_db_type: str = "pgvector"
    collection_name: str | None = None
    kb_metadata: dict[str, Any] = field(default_factory=dict)

    # Advanced features
    chunk_context_model: str | None = None
    enrichment_schema: Any | None = None
    reranker_model: str | None = None
    multi_vector_fields: list[str] = field(default_factory=list)

    # Contextual retrieval config
    contextual_mode: str = "field"
    contextual_batch_size: int = 10
    context_max_chars: int = 320

    # Multi-vector config
    default_title_alpha: float | None = None
    default_field_alphas: dict[str, float] | None = None

    # Reranking config
    reranker_top_n: int = 10

    # Query processing
    enable_query_processors: bool | None = None
    query_processor_config: dict[str, Any] = field(default_factory=dict)

    # Website crawling
    max_crawl_depth: int = 3
    max_crawl_pages: int = 20
    crawl_delay: float = 1.0
    exclude_patterns: list[str] | None = None
    include_patterns: list[str] | None = None

    def __post_init__(self):
        """Validate and normalize config after initialization."""
        # Ensure lists are not None
        if self.source_paths is None:
            self.source_paths = []
        if self.tags is None:
            self.tags = []
        if self.multi_vector_fields is None:
            self.multi_vector_fields = []
        if self.kb_metadata is None:
            self.kb_metadata = {}
        if self.query_processor_config is None:
            self.query_processor_config = {}

        # Set collection_name default
        if self.collection_name is None:
            self.collection_name = self.name

        # Set multi-vector defaults
        if self.default_title_alpha is None:
            self.default_title_alpha = 0.1
        if self.default_field_alphas is None:
            # Only enable default field weighting for fields that are actually configured.
            self.default_field_alphas = {
                field: 0.05 for field in ("summary", "description") if field in self.multi_vector_fields
            }
        else:
            # Keep only valid numeric alphas for configured multi-vector fields.
            self.default_field_alphas = {
                str(field): float(alpha)
                for field, alpha in self.default_field_alphas.items()
                if field in self.multi_vector_fields and isinstance(alpha, int | float)
            }

        # Query processors off by default — opt in per search for research/complex queries
        if self.enable_query_processors is None:
            self.enable_query_processors = False

        # Fall back to current request tenant if not explicitly set
        if self.tenant is None:
            from framework.database.connection import get_current_tenant

            self.tenant = get_current_tenant()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "KBConfig":
        """Create KBConfig from a dictionary."""
        # Filter to only valid fields
        valid_fields = {f.name for f in cls.__dataclass_fields__.values()}
        filtered_data = {k: v for k, v in data.items() if k in valid_fields}
        return cls(**filtered_data)

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for serialization."""
        from dataclasses import asdict

        return asdict(self)


def create_kb_config(
    name: str,
    description: str,
    **kwargs,
) -> KBConfig:
    """
    Factory function to create KBConfig with named parameters.

    This provides backwards compatibility with the old KnowledgeBase
    constructor that accepted many keyword arguments.

    Args:
        name: Knowledge base name (required)
        description: Knowledge base description (required)
        **kwargs: All other KBConfig parameters

    Returns:
        Configured KBConfig instance
    """
    return KBConfig(name=name, description=description, **kwargs)
