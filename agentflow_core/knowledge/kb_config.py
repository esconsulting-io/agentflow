"""The exact settings a knowledge base stores in ``knowledge_bases.config``.

``KnowledgeBaseSettings`` is the one model for those settings. A ``KnowledgeBase`` is constructed with it, its
setting attributes read and write it, and its row config is the model's JSON dump plus the processing
``cache_fingerprint``. A stored config is parsed exactly by ``parse_stored_config``: an unknown key, a missing key or
a malformed value is an error. Absent ``text_search_config`` retains legacy English.
"""

from __future__ import annotations

import re
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictStr, model_validator

from agentflow_core.knowledge.chunking import ChunkingStrategy
from agentflow_core.knowledge.constants import DEFAULT_CONTEXT_MAX_CHARS
from agentflow_core.knowledge.enrichment.models import EnrichmentSchema

# PostgreSQL's built-in dictionaries; language selection never changes semantic embeddings.
TextSearchConfiguration = Literal[
    "simple",
    "arabic",
    "armenian",
    "basque",
    "catalan",
    "danish",
    "dutch",
    "english",
    "finnish",
    "french",
    "german",
    "greek",
    "hindi",
    "hungarian",
    "indonesian",
    "irish",
    "italian",
    "lithuanian",
    "nepali",
    "norwegian",
    "portuguese",
    "romanian",
    "russian",
    "serbian",
    "spanish",
    "swedish",
    "tamil",
    "turkish",
    "yiddish",
]

REMOVED_SOURCE_TYPES = frozenset({"url"})

# The vector fields a knowledge base can index beside the chunk body, each in its fixed
# ``kb_documents.<field>_embedding`` column. ``title`` embeds the document title (the section
# heading when the document has none); ``context`` holds contextual-retrieval text and is
# indexed by every KB with a contextual model.
KB_VECTOR_FIELDS: tuple[str, ...] = ("title", "description", "context")

VectorField = Literal["title", "description", "context"]
KnowledgeBaseSourceType = Literal["file", "pdf", "docx", "powerpoint", "excel", "website", "url"]

CACHE_FINGERPRINT_KEY = "cache_fingerprint"
_FINGERPRINT_PATTERN = re.compile(r"[0-9a-f]{64}")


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


class KnowledgeBaseSettings(BaseModel):
    """A knowledge base's stored settings.

    Defaults apply on construction; stored configs require every original field. Absent ``text_search_config``
    preserves the legacy English search contract.
    ``embedding_model`` has no default: it is the model the KB's chunks are embedded with, resolved for the tenant
    when the KB is created and changed only by a rebuild (``KnowledgeBase.adopt_tenant_embedding_model``).
    """

    model_config = ConfigDict(extra="forbid", strict=True, validate_assignment=True)

    source_type: KnowledgeBaseSourceType = "file"
    source_paths: list[StrictStr] = Field(default_factory=list)
    # Configured paths the last completed build produced no chunks for (empty extraction, vanished staging file).
    chunkless_source_paths: list[StrictStr] = Field(default_factory=list)
    # ``None`` means "auto": each file's per-document-type default size applies; an int overrides uniformly.
    chunk_size: int | None = Field(default=None, gt=0)
    overlap_percentage: float = Field(default=0.15, ge=0.0, lt=1.0, allow_inf_nan=False)
    # ``None`` means each document type's default strategy.
    chunking_strategy: ChunkingStrategy | None = Field(default=None, strict=False)
    embedding_model: StrictStr = Field(min_length=1)
    tags: list[StrictStr] = Field(default_factory=list)
    group: StrictStr = "Knowledge Bases"
    icon: StrictStr = "database"
    icon_variant: StrictStr = "outline"
    icon_color: StrictStr = "blue"
    animation_type: StrictStr = "none"
    enrichment_schema: EnrichmentSchema | None = Field(default=None, strict=False)
    contextual_model: StrictStr | None = None
    contextual_batch_size: int = Field(default=10, gt=0)
    context_max_chars: int = Field(default=DEFAULT_CONTEXT_MAX_CHARS, gt=0)
    multi_vector_fields: list[VectorField] = Field(default_factory=list)
    default_title_alpha: float = Field(default=0.1, allow_inf_nan=False)
    default_field_alphas: dict[VectorField, float] = Field(default_factory=dict)
    text_search_config: TextSearchConfiguration = "english"
    reranker_model: StrictStr | None = None
    reranker_top_n: int = Field(default=10, gt=0)
    # Source-specific settings keyed by source kind (``website`` crawl knobs, the ``file`` image-text policy)
    # plus the processing status and refresh/reindex flags their writers own.
    source_config: dict[StrictStr, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _default_indexed_field_weights(cls, value: Any) -> Any:
        # Stored configs supply this field; creation and managed source sync may omit it.
        if not isinstance(value, dict) or "default_field_alphas" in value:
            return value
        fields = value.get("multi_vector_fields")
        if not isinstance(fields, list):
            return value
        weights: dict[VectorField, float] = {}
        if "description" in fields:
            weights["description"] = 0.05
        if "context" in fields and value.get("contextual_model") is not None:
            weights["context"] = 0.2
        return {**value, "default_field_alphas": weights}

    @model_validator(mode="after")
    def _vector_fields_are_consistent(self) -> Self:
        if len(set(self.multi_vector_fields)) != len(self.multi_vector_fields):
            raise ValueError(f"multi_vector_fields names a field twice: {self.multi_vector_fields}")
        if self.contextual_model is not None and "context" not in self.multi_vector_fields:
            raise ValueError("A knowledge base with a contextual model indexes the 'context' vector field")
        unconfigured = sorted(set(self.default_field_alphas) - set(self.multi_vector_fields))
        if unconfigured:
            raise ValueError(f"default_field_alphas weights fields that are not indexed: {unconfigured}")
        return self

    def config_dump(self) -> dict[str, Any]:
        """The settings as stored in the row config, without the cache fingerprint."""
        # Absence is the supported legacy English contract, including ordinary old-reader writes.
        return self.model_dump(
            mode="json", exclude={"text_search_config"} if self.text_search_config == "english" else set()
        )


def parse_stored_config(config: object) -> tuple[KnowledgeBaseSettings, str]:
    """Parse a stored row config exactly into its settings and its processing fingerprint.

    Raises ``ValueError`` (a pydantic ``ValidationError`` for a malformed value) when a key is unknown or missing,
    a value is malformed, the fingerprint is not 64 lowercase hex characters, or a chunkless path is not configured.
    The new optional keyword dictionary alone defaults to the supported legacy English behavior.
    """
    if not isinstance(config, dict):
        raise ValueError("Knowledge-base config must be an object")
    settings_data = dict(config)
    fingerprint = settings_data.pop(CACHE_FINGERPRINT_KEY, None)
    if not isinstance(fingerprint, str) or _FINGERPRINT_PATTERN.fullmatch(fingerprint) is None:
        raise ValueError("Knowledge-base config needs an exact cache_fingerprint")
    missing = sorted(set(KnowledgeBaseSettings.model_fields) - {"text_search_config"} - set(settings_data))
    if missing:
        raise ValueError(f"Knowledge-base config is missing {missing}")
    settings = KnowledgeBaseSettings.model_validate(settings_data)
    unconfigured = sorted(set(settings.chunkless_source_paths) - set(settings.source_paths))
    if unconfigured:
        raise ValueError(f"Knowledge-base config lists chunkless paths that are not configured: {unconfigured}")
    return settings, fingerprint
