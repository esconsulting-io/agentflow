"""
Enrichment service for metadata extraction with PostgreSQL caching.
"""
import asyncio
import json
from typing import Any

from framework.knowledge.enrichment.models import EnrichmentSchema
from framework.logging.enhanced_logger import get_logger
from framework.llm.task_executor import OperationConfig, OperationItem, execute_operation
from framework.services.enrichment_cache import EnrichmentCache
from framework.knowledge.enrichment.processor import EnrichmentProcessor

logger = get_logger()


class EnrichmentService:
    """Enrichment service with caching and retry logic."""

    def __init__(self, db=None, cache_ttl_days: int = 30):
        """Initialize enrichment service."""
        self.cache = EnrichmentCache(redis_client=None, db=db, ttl_days=cache_ttl_days, enable_redis=False)
        self.max_concurrent_enrichments = 10
        self._semaphore = asyncio.Semaphore(self.max_concurrent_enrichments)
        self.max_retries = 3
        self.retry_delay_base = 1.0
        self.retry_backoff_factor = 2.0

    async def enrich_batch(self, items: list[tuple[str, dict[str, Any] | None]], schema: EnrichmentSchema,
                          runtime_categories: dict[str, list[str]] | None = None) -> list[dict[str, Any]]:
        """Enrich multiple items using centralized batch service."""
        config = self._build_operation_config(schema, runtime_categories, items)
        results = await execute_operation(
            config,
            tenant_id=None,
            max_concurrent=self.max_concurrent_enrichments,
        )

        formatted_results = []
        for record in results:
            if record["success"]:
                formatted_results.append(
                    {
                        "metadata": record["result"] if isinstance(record["result"], dict) else {},
                        "success": True,
                        "warnings": [],
                        "failed_fields": [],
                    }
                )
            else:
                formatted_results.append(
                    {
                        "metadata": {},
                        "success": False,
                        "warnings": [record["error"]],
                        "failed_fields": [],
                    }
                )

        logger.info(f"Batch enriched {len(items)} items")
        return formatted_results

    def _build_operation_config(
        self,
        schema: EnrichmentSchema,
        runtime_categories: dict[str, list[str]] | None,
        items: list[tuple[str, dict[str, Any] | None]],
    ) -> OperationConfig:
        """Translate enrichment schema into OperationConfig."""

        field_definitions = [json.dumps(field.model_dump()) for field in schema.fields]
        instructions = "\n".join(field_definitions)
        system_prompt = "You are a metadata extraction assistant. Return only valid JSON."
        user_template = (
            "{content}\n\nFields to extract (JSON definitions):\n"
            f"{instructions}\n"
            "Incorporate metadata when present."
        )
        if runtime_categories:
            user_template += "\nRuntime categories:\n" + json.dumps(runtime_categories)

        operation_items = []
        for idx, (content, context) in enumerate(items):
            payload = {"content": content}
            if context:
                payload.update(context)
            operation_items.append(OperationItem(id=str(idx), payload=payload))

        return OperationConfig(
            operation="enrich",
            system_prompt=system_prompt,
            user_prompt_template=user_template,
            template_name=None,
            response_format={"type": "json_object"},
            model=schema.model,
            temperature=schema.temperature,
            max_tokens=schema.max_tokens,
            items=operation_items,
        )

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
            "cache_stats": await self.cache.get_stats(),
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

