"""
Enrichment Cache - Multi-tier caching for LLM enrichment results

Provides transparent caching with Redis (hot) and PostgreSQL (cold) fallback.
Reduces costs by avoiding duplicate LLM calls for identical content.
"""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class EnrichmentCache:
    """
    Multi-tier cache for enrichment results.
    
    Architecture:
    - Tier 1 (Hot): Redis - Fast (~1ms), volatile
    - Tier 2 (Cold): PostgreSQL - Persistent (~5ms), durable
    
    Cache Key Strategy:
    - SHA256(content + schema_json) for deterministic lookups
    - Prevents cache poisoning and ensures consistency
    """

    def __init__(
        self,
        redis_client=None,
        db=None,
        ttl_days: int = 30,
        enable_redis: bool = True,
        enable_postgres: bool = True,
    ):
        """
        Initialize enrichment cache.
        
        Args:
            redis_client: Optional Redis client for hot cache
            db: Optional database connection for cold cache
            ttl_days: Time-to-live for cache entries (default: 30 days)
            enable_redis: Enable Redis caching (default: True)
            enable_postgres: Enable PostgreSQL caching (default: True)
        """
        self.redis = redis_client if enable_redis else None
        self.db = db if enable_postgres else None
        self.ttl_days = ttl_days
        self.ttl_seconds = ttl_days * 86400
        
        # Statistics
        self.stats = {
            "redis_hits": 0,
            "postgres_hits": 0,
            "misses": 0,
            "writes": 0,
        }
        
        logger.info(
            f"EnrichmentCache initialized (Redis: {bool(self.redis)}, "
            f"PostgreSQL: {bool(self.db)}, TTL: {ttl_days} days)"
        )

    def _generate_cache_key(self, content: str, schema_dict: dict[str, Any]) -> str:
        """
        Generate deterministic cache key from content and schema.
        
        Args:
            content: Content to enrich
            schema_dict: Enrichment schema as dict
            
        Returns:
            SHA256 hash as cache key
        """
        # Normalize schema for consistent hashing
        schema_json = json.dumps(schema_dict, sort_keys=True)
        
        # Combine content and schema
        combined = f"{content}|{schema_json}"
        
        # Generate SHA256 hash
        content_hash = hashlib.sha256(combined.encode("utf-8")).hexdigest()
        
        return f"enrichment:{content_hash}"

    async def get(
        self,
        content: str,
        schema_dict: dict[str, Any],
    ) -> dict[str, Any] | None:
        """
        Get cached enrichment result.
        
        Tries Redis first (hot cache), then PostgreSQL (cold cache).
        
        Args:
            content: Content that was enriched
            schema_dict: Schema used for enrichment
            
        Returns:
            Cached enrichment result or None if not found
        """
        cache_key = self._generate_cache_key(content, schema_dict)
        
        # Try Redis first (hot cache)
        if self.redis:
            try:
                cached = await self._get_from_redis(cache_key)
                if cached:
                    self.stats["redis_hits"] += 1
                    logger.debug(f"Redis cache hit: {cache_key[:16]}...")
                    return cached
            except Exception as e:
                logger.warning(f"Redis cache lookup failed: {e}")
        
        # Try PostgreSQL (cold cache)
        if self.db:
            try:
                cached = await self._get_from_postgres(cache_key)
                if cached:
                    self.stats["postgres_hits"] += 1
                    logger.debug(f"PostgreSQL cache hit: {cache_key[:16]}...")
                    
                    # Promote to Redis for future fast access
                    if self.redis:
                        try:
                            await self._set_in_redis(cache_key, cached)
                        except Exception:
                            pass  # Non-critical
                    
                    return cached
            except Exception as e:
                logger.warning(f"PostgreSQL cache lookup failed: {e}")
        
        # Cache miss
        self.stats["misses"] += 1
        return None

    async def set(
        self,
        content: str,
        schema_dict: dict[str, Any],
        enrichment_result: dict[str, Any],
    ) -> None:
        """
        Store enrichment result in cache.
        
        Writes to both Redis and PostgreSQL for redundancy.
        
        Args:
            content: Content that was enriched
            schema_dict: Schema used for enrichment
            enrichment_result: Enrichment result to cache
        """
        cache_key = self._generate_cache_key(content, schema_dict)
        
        # Write to Redis (hot cache)
        if self.redis:
            try:
                await self._set_in_redis(cache_key, enrichment_result)
            except Exception as e:
                logger.warning(f"Redis cache write failed: {e}")
        
        # Write to PostgreSQL (cold cache)
        if self.db:
            try:
                await self._set_in_postgres(cache_key, enrichment_result, content, schema_dict)
            except Exception as e:
                logger.warning(f"PostgreSQL cache write failed: {e}")
        
        self.stats["writes"] += 1
        logger.debug(f"Cached enrichment result: {cache_key[:16]}...")

    async def _get_from_redis(self, cache_key: str) -> dict[str, Any] | None:
        """Get from Redis cache."""
        if not self.redis:
            return None
        
        # Redis operations are sync in redis-py, wrap in to_thread
        import asyncio
        
        def get_sync():
            value = self.redis.get(cache_key)
            if value:
                return json.loads(value)
            return None
        
        return await asyncio.to_thread(get_sync)

    async def _set_in_redis(self, cache_key: str, value: dict[str, Any]) -> None:
        """Set in Redis cache with TTL."""
        if not self.redis:
            return
        
        import asyncio
        
        def set_sync():
            self.redis.setex(
                cache_key,
                self.ttl_seconds,
                json.dumps(value)
            )
        
        await asyncio.to_thread(set_sync)

    async def _get_from_postgres(self, cache_key: str) -> dict[str, Any] | None:
        """Get from PostgreSQL cache."""
        from framework.database.connection import get_database
        from framework.database.migration_models import EnrichmentCacheModel
        import sqlalchemy as sa
        
        db = await get_database()
        
        async with db.async_session_factory() as session:
            # Look up by cache key
            result = await session.execute(
                sa.select(EnrichmentCacheModel)
                .where(EnrichmentCacheModel.cache_key == cache_key)
                .where(EnrichmentCacheModel.expires_at > datetime.now(timezone.utc))
            )
            record = result.scalar_one_or_none()
            
            if record:
                # Update access tracking
                record.accessed_at = datetime.now(timezone.utc)
                record.access_count += 1
                await session.commit()
                
                return {
                    "metadata": record.enriched_metadata,
                    "model_used": record.model_used,
                    "processing_time_ms": 0,  # Cached result
                    "success": True,
                    "warnings": [],
                    "failed_fields": [],
                    "cached": True,
                }
            
            return None

    async def _set_in_postgres(
        self,
        cache_key: str,
        enrichment_result: dict[str, Any],
        content: str,
        schema_dict: dict[str, Any],
    ) -> None:
        """Set in PostgreSQL cache."""
        from framework.database.connection import get_database
        from framework.database.migration_models import EnrichmentCacheModel
        import sqlalchemy as sa
        import uuid
        
        db = await get_database()
        
        # Generate schema hash for grouping
        schema_json = json.dumps(schema_dict, sort_keys=True)
        schema_hash = hashlib.sha256(schema_json.encode("utf-8")).hexdigest()
        
        # Generate content hash
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        
        async with db.async_session_factory() as session:
            # Check if exists
            result = await session.execute(
                sa.select(EnrichmentCacheModel)
                .where(EnrichmentCacheModel.cache_key == cache_key)
            )
            existing = result.scalar_one_or_none()
            
            if existing:
                # Update existing
                existing.enriched_metadata = enrichment_result.get("metadata", {})
                existing.model_used = enrichment_result.get("model_used")
                existing.accessed_at = datetime.now(timezone.utc)
                existing.access_count += 1
                existing.expires_at = datetime.now(timezone.utc) + timedelta(days=self.ttl_days)
            else:
                # Insert new
                cache_record = EnrichmentCacheModel(
                    id=uuid.uuid4(),
                    cache_key=cache_key,
                    content_hash=content_hash,
                    schema_hash=schema_hash,
                    enriched_metadata=enrichment_result.get("metadata", {}),
                    model_used=enrichment_result.get("model_used"),
                    created_at=datetime.now(timezone.utc),
                    accessed_at=datetime.now(timezone.utc),
                    expires_at=datetime.now(timezone.utc) + timedelta(days=self.ttl_days),
                    access_count=1,
                )
                session.add(cache_record)
            
            await session.commit()

    def get_stats(self) -> dict[str, Any]:
        """Get cache statistics."""
        total_requests = sum([
            self.stats["redis_hits"],
            self.stats["postgres_hits"],
            self.stats["misses"]
        ])
        
        hit_rate = 0.0
        if total_requests > 0:
            hits = self.stats["redis_hits"] + self.stats["postgres_hits"]
            hit_rate = (hits / total_requests) * 100
        
        return {
            **self.stats,
            "total_requests": total_requests,
            "hit_rate_pct": round(hit_rate, 2),
            "redis_enabled": bool(self.redis),
            "postgres_enabled": bool(self.db),
        }


__all__ = ["EnrichmentCache"]




