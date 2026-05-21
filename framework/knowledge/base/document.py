"""Document model for knowledge-base ingestion and retrieval."""

from typing import Any
import uuid

from pydantic import BaseModel, ConfigDict, Field


class Document(BaseModel):
    """Text document exchanged by knowledge sources, chunkers, and vector stores."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    content: str = Field(description="Primary text content of the document")
    metadata: dict[str, Any] = Field(default_factory=dict)
    chunk_index: int | None = Field(None, description="Index if this is a chunk of a larger document")
    parent_doc_id: str | None = Field(None, description="ID of parent document if this is a chunk")
    chunk_type: str | None = Field(None, description="Type of chunk (e.g., 'semantic', 'page', 'section')")

    model_config = ConfigDict(arbitrary_types_allowed=True)

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for serialization."""
        return self.model_dump() if hasattr(self, "model_dump") else self.dict()

    @classmethod
    def from_document_like(cls, document_like: Any) -> "Document":
        """
        Convert from a document-like object.

        Args:
            document_like: Document-like object with id, content, metadata attributes

        Returns:
            Document instance
        """
        doc_id = getattr(document_like, "id", str(uuid.uuid4()))
        content = getattr(document_like, "content", "")
        metadata = dict(getattr(document_like, "metadata", {}) or {})
        return cls(id=doc_id, content=content, metadata=metadata)

    def __str__(self) -> str:
        """String representation showing a content preview."""
        content_preview = self.content[:100] + "..." if len(self.content) > 100 else self.content
        return f"Document(id='{self.id[:8]}...', content='{content_preview}')"

    def __repr__(self) -> str:
        """Detailed representation for debugging."""
        return f"Document(id='{self.id}', content_length={len(self.content)})"
