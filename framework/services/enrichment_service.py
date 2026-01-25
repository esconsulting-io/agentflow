"""
Enrichment service for metadata extraction with PostgreSQL caching.

This is the high-level service that wraps EnrichmentProcessor with:
- PostgreSQL/Redis caching to avoid redundant LLM calls
- Retry logic with exponential backoff for transient failures

For direct LLM enrichment without caching, use EnrichmentProcessor directly.
"""

import asyncio
from typing import Any

from framework.knowledge.enrichment.models import EnrichmentSchema
from framework.knowledge.enrichment.processor import EnrichmentProcessor
from framework.logging.enhanced_logger import get_logger
from framework.services.enrichment_cache import EnrichmentCache

logger = get_logger()


class EnrichmentService:
    """
    Enrichment service with caching and retry logic.
    
    Wraps EnrichmentProcessor to provide:
    - Result caching (PostgreSQL with optional Redis hot tier)
    - Retry logic with exponential backoff
    - Concurrency control via semaphore
    """

    def __init__(self, db=None, cache_ttl_days: int = 30):
        """Initialize enrichment service."""
        self.cache = EnrichmentCache(redis_client=None, db=db, ttl_days=cache_ttl_days, enable_redis=False)
        self.max_concurrent_enrichments = 10
        self._semaphore = asyncio.Semaphore(self.max_concurrent_enrichments)
        self.max_retries = 3
        self.retry_delay_base = 1.0
        self.retry_backoff_factor = 2.0

    async def enrich_batch(
        self,
        items: list[tuple[str, dict[str, Any] | None]],
        schema: EnrichmentSchema,
        runtime_categories: dict[str, list[str]] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Enrich multiple items with caching and retry.
        
        Args:
            items: List of (content, context) tuples
            schema: EnrichmentSchema defining fields to extract
            runtime_categories: Optional category overrides
            
        Returns:
            List of result dicts with success, metadata, warnings, failed_fields
        """
        if not items:
            return []

        # Use enrich_single() so each item benefits from caching/retry.
        tasks = [
            self.enrich_single(
                content=content,
                schema=schema,
                context=context,
                runtime_categories=runtime_categories,
            )
            for content, context in items
        ]
        results = await asyncio.gather(*tasks, return_exceptions=False)

        logger.info(f"Batch enriched {len(items)} items")
        return results

    async def enrich_single(
        self,
        content: str,
        schema: EnrichmentSchema,
        context: dict[str, Any] | None = None,
        runtime_categories: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        """
        Enrich a single content item with caching and retry.
        
        Args:
            content: Content to enrich
            schema: Enrichment schema
            context: Optional context dict
            runtime_categories: Runtime category overrides
            
        Returns:
            Enrichment result dict
        """
        # Try cache first
        schema_dict = schema.model_dump() if hasattr(schema, "model_dump") else schema.dict()
        cached = await self.cache.get(content, schema_dict)
        
        if cached:
            return cached
        
        # Cache miss - enrich with retry
        async with self._semaphore:
            result = await self._enrich_with_retry(
                content,
                schema,
                context,
                runtime_categories,
            )
        
        # Cache result
        await self.cache.set(content, schema_dict, result)
        
        return result

    async def _enrich_with_retry(
        self,
        content: str,
        schema: EnrichmentSchema,
        context: dict[str, Any] | None,
        runtime_categories: dict[str, list[str]] | None,
    ) -> dict[str, Any]:
        """
        Enrich with exponential backoff retry.
        
        Retries on transient LLM failures (rate limits, timeouts).
        """
        processor = EnrichmentProcessor(schema)
        
        for attempt in range(self.max_retries):
            try:
                result = await processor.enrich(
                    content,
                    runtime_categories=runtime_categories,
                    context=context,
                )
                
                # Success
                return result
            
            except Exception as e:
                error_msg = str(e).lower()
                
                # Check if retryable error
                is_retryable = any(
                    keyword in error_msg
                    for keyword in ["rate limit", "timeout", "503", "502", "429"]
                )
                
                if not is_retryable or attempt == self.max_retries - 1:
                    # Non-retryable or final attempt - fail
                    logger.error(f"Enrichment failed after {attempt + 1} attempts: {e}")
                    return {
                        "metadata": {},
                        "model_used": schema.model,
                        "processing_time_ms": 0,
                        "success": False,
                        "warnings": [str(e)],
                        "failed_fields": [f.name for f in schema.fields],
                    }
                
                # Retry with backoff
                delay = self.retry_delay_base * (self.retry_backoff_factor ** attempt)
                logger.warning(
                    f"Enrichment attempt {attempt + 1} failed: {e}. "
                    f"Retrying in {delay}s..."
                )
                await asyncio.sleep(delay)
        
        # Should never reach here
        return {
            "metadata": {},
            "model_used": schema.model,
            "success": False,
            "warnings": ["Max retries exceeded"],
            "failed_fields": [],
        }

    async def get_service_stats(self) -> dict[str, Any]:
        """Get service statistics."""
        return {
            "cache_stats": self.cache.get_stats(),
            "max_concurrent": self.max_concurrent_enrichments,
        }


# Singleton instance
_enrichment_service: EnrichmentService | None = None


def get_enrichment_service(
    db=None,
    cache_ttl_days: int = 30,
) -> EnrichmentService:
    """
    Get or create the singleton enrichment service.
    
    Args:
        db: Optional database connection for caching
        cache_ttl_days: Cache TTL
        
    Returns:
        EnrichmentService instance
    """
    global _enrichment_service
    
    if _enrichment_service is None:
        _enrichment_service = EnrichmentService(
            db=db,
            cache_ttl_days=cache_ttl_days,
        )
    
    return _enrichment_service


__all__ = ["EnrichmentService", "get_enrichment_service"]

