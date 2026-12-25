"""
Knowledge Enrichment Module

Provides structured metadata extraction from documents, emails, meetings,
and other content using LLM-based processing.

Quick Start:
    >>> from framework.knowledge.enrichment import EnrichmentSchema, EnrichmentField, EnrichmentProcessor
    >>> from framework.knowledge.enrichment import EnrichmentType, CategoryMode
    >>>
    >>> # Define what to extract
    >>> schema = EnrichmentSchema(
    ...     fields=[
    ...         EnrichmentField(
    ...             name="category",
    ...             type=EnrichmentType.CATEGORY,
    ...             categories=["Sales", "Support", "Marketing"],
    ...             category_mode=CategoryMode.SINGLE
    ...         ),
    ...         EnrichmentField(
    ...             name="sentiment",
    ...             type=EnrichmentType.SENTIMENT
    ...         )
    ...     ]
    ... )
    >>>
    >>> # Process content
    >>> processor = EnrichmentProcessor(schema)
    >>> [result] = await processor.enrich_batch([("Email content here...", None)])
    >>> print(result["metadata"])  # {"category": "Sales", "sentiment": "positive"}
"""

from agentflow_core.knowledge.enrichment.models import (
    CategoryMode,
    EnrichmentField,
    EnrichmentSchema,
    EnrichmentType,
)
from agentflow_core.knowledge.enrichment.processor import EnrichmentProcessor

__all__ = [
    "EnrichmentType",
    "CategoryMode",
    "EnrichmentField",
    "EnrichmentSchema",
    "EnrichmentProcessor",
]
