"""
KBConfig - Configuration dataclass for KnowledgeBase.

This module extracts the configuration parameters from KnowledgeBase
into an immutable dataclass for better organization and type safety.
"""

from dataclasses import dataclass, field
from typing import Any

REMOVED_SOURCE_TYPES = frozenset({"url"})

# The vector fields a knowledge base can index beside the chunk body, each in its fixed
# ``kb_documents.<field>_embedding`` column. ``title`` embeds the document title (the section
# heading when the document has none); ``context`` holds contextual-retrieval text and is added
# for every KB with a contextual model.
KB_VECTOR_FIELDS: tuple[str, ...] = ("title", "description", "context")


class RemovedKnowledgeSourceTypeError(ValueError):
    """A stored knowledge base uses a source type that AgentFlow no longer supports.

    Raised when such a KB is initialized for search or asked to build from its source. Metadata-only
    loads still succeed, so the KB stays listable and deletable.
    """

    def __init__(self, *, kb_name: str, source_type: str) -> None:
        self.kb_name = kb_name
        self.source_type = source_type
        super().__init__(
            f"Knowledge base '{kb_name}' uses the removed '{source_type}' source type. "
            "Recreate it as a website knowledge base and delete this one."
        )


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

    Example: KBConfig is built internally by ``KnowledgeBase.__init__``;
    callers normally construct a ``KnowledgeBase`` with the same keyword
    arguments and don't touch this dataclass directly.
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
    icon: str = "database"
    icon_variant: str = "outline"
    icon_color: str = "blue"
    animation_type: str = "none"

    # Chunking configuration. ``chunk_size=None`` means "auto": each file's
    # per-document-type YAML default size applies; an int is a uniform override.
    chunk_size: int | None = None
    overlap_percentage: float = 0.15
    chunking_strategy: str | None = None
    embedding_model: str | None = None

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
    contextual_batch_size: int = 10
    context_max_chars: int = 320

    # Multi-vector config
    default_title_alpha: float | None = None
    default_field_alphas: dict[str, float] | None = None

    # Reranking config
    reranker_top_n: int = 10

    # Query processing — per-processor config overrides for
    # MultiQueryProcessor / HyDEProcessor. Keys: "multi_query", "hyde".
    query_processor_config: dict[str, Any] = field(default_factory=dict)

    # Source-specific config bag — keyed by source_type. Only ever populated
    # for sources that have their own knobs (e.g. ``"website": {max_depth, ...}``).
    # File-backed KBs use the "file" entry for their pinned image transcription policy.
    source_config: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        """Validate and normalize config after initialization."""
        # Set collection_name default
        if self.collection_name is None:
            self.collection_name = self.name

        unknown_fields = sorted(set(self.multi_vector_fields) - set(KB_VECTOR_FIELDS))
        if unknown_fields:
            raise ValueError(
                f"Knowledge base '{self.name}' names unknown vector fields {unknown_fields}; "
                f"allowed fields are {list(KB_VECTOR_FIELDS)}"
            )

        # Set multi-vector defaults
        if self.default_title_alpha is None:
            self.default_title_alpha = 0.1
        if self.default_field_alphas is None:
            # Only enable default field weighting for fields that are actually configured.
            self.default_field_alphas = {field: 0.05 for field in ("description",) if field in self.multi_vector_fields}
        else:
            # Keep only valid numeric alphas for configured multi-vector fields.
            self.default_field_alphas = {
                str(field): float(alpha)
                for field, alpha in self.default_field_alphas.items()
                if field in self.multi_vector_fields and isinstance(alpha, int | float)
            }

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
