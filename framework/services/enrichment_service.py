"""
Enrichment Service - Centralized metadata enrichment with caching

Provides scalable, cached, async enrichment for all content types:
- Knowledge base chunks
- Email messages  
- Meeting transcripts
- Any text content

Features:
- PostgreSQL caching (deterministic, persistent)
- Retry logic with exponential backoff
- Async processing (non-blocking)
- Reusable across entire application
"""

import asyncio
from typing import Any

from framework.knowledge.enrichment.models import EnrichmentSchema
from framework.logging.enhanced_logger import get_logger
from framework.services.enrichment_cache import EnrichmentCache
from framework.services.service_registry import ServiceRegistry

logger = get_logger()


class EnrichmentService:
    """
    Centralized enrichment service with caching and retry logic.
    
    Simple, synchronous enrichment with transparent caching.
    
    Usage:
        # Enrich single item (with automatic caching)
        result = await enrichment_service.enrich_single(
            content="text to enrich",
            schema=my_schema
        )
        
        # Enrich batch (parallel processing)
        results = await enrichment_service.enrich_batch(
            items=[("chunk1", {}), ("chunk2", {})],
            schema=my_schema
        )
    """

    def __init__(self, db=None, cache_ttl_days: int = 30):
        """
        Initialize enrichment service.
        
        Args:
            db: Database connection for PostgreSQL caching
            cache_ttl_days: Cache TTL in days (default: 30)
        """
        self.cache = EnrichmentCache(
            redis_client=None,  # Skip Redis - PostgreSQL only
            db=db,
            ttl_days=cache_ttl_days,
            enable_redis=False,  # Explicitly disable
        )
        
        # Service dependencies (lazy loaded)
        self._llm_service = None
        
        # Concurrency limits for batch operations
        self.max_concurrent_enrichments = 10
        self._semaphore = asyncio.Semaphore(self.max_concurrent_enrichments)
        
        # Retry configuration
        self.max_retries = 3
        self.retry_delay_base = 1.0  # seconds
        self.retry_backoff_factor = 2.0
        
        logger.info("EnrichmentService initialized with PostgreSQL caching")

    @property
    def llm_service(self):
        """Get LLM service from registry."""
        if self._llm_service is None:
            self._llm_service = ServiceRegistry.get("llm_service")
        return self._llm_service

    async def enrich_batch(
        self,
        items: list[tuple[str, dict[str, Any] | None]],
        schema: EnrichmentSchema,
        runtime_categories: dict[str, list[str]] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Enrich multiple items in parallel with caching.
        
        Args:
            items: List of (content, context) tuples to enrich
            schema: Enrichment schema defining what to extract
            runtime_categories: Runtime category overrides
            
        Returns:
            List of enrichment results (same order as input)
        """
        tasks = [
            self.enrich_single(
                content,
                schema,
                context=context,
                runtime_categories=runtime_categories
            )
            for content, context in items
        ]
        
        # Process in parallel with concurrency limit
        results = []
        for i in range(0, len(tasks), self.max_concurrent_enrichments):
            batch = tasks[i:i + self.max_concurrent_enrichments]
            batch_results = await asyncio.gather(*batch, return_exceptions=True)
            
            # Convert exceptions to error results
            for result in batch_results:
                if isinstance(result, Exception):
                    results.append({
                        "metadata": {},
                        "success": False,
                        "warnings": [str(result)],
                        "failed_fields": [],
                    })
                else:
                    results.append(result)
        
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
        from framework.knowledge.enrichment.processor import EnrichmentProcessor
        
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
            "cache_stats": await self.cache.get_stats(),
            "max_concurrent": self.max_concurrent_enrichments,
        }


# Singleton instance - will be registered in ServiceRegistry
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

