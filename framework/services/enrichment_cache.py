"""
Enrichment cache with Redis (hot) and PostgreSQL (cold) tiers.
"""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()


class EnrichmentCache:
    """Multi-tier cache for enrichment results (Redis hot, PostgreSQL cold)."""

    def __init__(self, redis_client=None, db=None, ttl_days: int = 30, enable_redis: bool = True, enable_postgres: bool = True):
        """Initialize enrichment cache."""
        self.redis = redis_client if enable_redis else None
        self.db = db if enable_postgres else None
        self.ttl_days = ttl_days
        self.ttl_seconds = ttl_days * 86400
        self.stats = {
            "redis_hits": 0,
            "postgres_hits": 0,
            "misses": 0,
            "writes": 0,
            "redis_get_errors": 0,
            "redis_set_errors": 0,
            "postgres_get_errors": 0,
            "postgres_set_errors": 0,
        }

    def _generate_cache_key(self, content: str, schema_dict: dict[str, Any]) -> str:
        """Generate deterministic cache key from content and schema."""
        combined = f"{content}|{json.dumps(schema_dict, sort_keys=True)}"
        return f"enrichment:{hashlib.sha256(combined.encode('utf-8')).hexdigest()}"

    async def get(self, content: str, schema_dict: dict[str, Any]) -> dict[str, Any] | None:
        """Get cached enrichment result (tries Redis, then PostgreSQL)."""
        cache_key = self._generate_cache_key(content, schema_dict)
        
        if self.redis:
            try:
                cached = await self._get_from_redis(cache_key)
                if cached:
                    self.stats["redis_hits"] += 1
                    return cached
            except Exception:
                self.stats["redis_get_errors"] += 1
        
        if self.db:
            try:
                cached = await self._get_from_postgres(cache_key)
                if cached:
                    self.stats["postgres_hits"] += 1
                    if self.redis:
                        try:
                            await self._set_in_redis(cache_key, cached)
                        except Exception:
                            self.stats["redis_set_errors"] += 1
                    return cached
            except Exception:
                self.stats["postgres_get_errors"] += 1
        
        self.stats["misses"] += 1
        return None

    async def set(self, content: str, schema_dict: dict[str, Any], enrichment_result: dict[str, Any]) -> None:
        """Store enrichment result in cache (writes to Redis and PostgreSQL)."""
        cache_key = self._generate_cache_key(content, schema_dict)
        
        if self.redis:
            try:
                await self._set_in_redis(cache_key, enrichment_result)
            except Exception:
                self.stats["redis_set_errors"] += 1
        
        if self.db:
            try:
                await self._set_in_postgres(cache_key, enrichment_result, content, schema_dict)
            except Exception:
                self.stats["postgres_set_errors"] += 1
        
        self.stats["writes"] += 1

    async def _get_from_redis(self, cache_key: str) -> dict[str, Any] | None:
        """Get from Redis cache. API verified: redis-py v4.x"""
        if not self.redis:
            return None
        def get_sync():
            value = self.redis.get(cache_key)
            return json.loads(value) if value else None
        return await run_with_timeout(get_sync, timeout_type="general", wrap_errors=False)

    async def _set_in_redis(self, cache_key: str, value: dict[str, Any]) -> None:
        """Set in Redis cache with TTL. API verified: redis-py v4.x"""
        if not self.redis:
            return
        def set_sync():
            return self.redis.setex(cache_key, self.ttl_seconds, json.dumps(value))
        await run_with_timeout(set_sync, timeout_type="general", wrap_errors=False)

    async def _get_from_postgres(self, cache_key: str) -> dict[str, Any] | None:
        """Get from PostgreSQL cache. API verified: postgresql v14+"""
        from framework.database.connection import get_database
        from framework.database.migration_models import EnrichmentCacheModel
        import sqlalchemy as sa
        
        async with (await get_database()).async_session_factory() as session:
            result = await session.execute(
                sa.select(EnrichmentCacheModel)
                .where(EnrichmentCacheModel.cache_key == cache_key)
                .where(EnrichmentCacheModel.expires_at > datetime.now(timezone.utc))
            )
            record = result.scalar_one_or_none()
            
            if record:
                record.accessed_at = utc_now_naive()
                record.access_count += 1
                await session.commit()
                return {
                    "metadata": record.enriched_metadata,
                    "model_used": record.model_used,
                    "processing_time_ms": 0,
                    "success": True,
                    "warnings": [],
                    "failed_fields": [],
                    "cached": True,
                }
            return None

    async def _set_in_postgres(self, cache_key: str, enrichment_result: dict[str, Any], content: str, schema_dict: dict[str, Any]) -> None:
        """Set in PostgreSQL cache. API verified: postgresql v14+"""
        from framework.database.connection import get_database
        from framework.database.migration_models import EnrichmentCacheModel
        import sqlalchemy as sa
        import uuid
        
        schema_hash = hashlib.sha256(json.dumps(schema_dict, sort_keys=True).encode("utf-8")).hexdigest()
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        
        async with (await get_database()).async_session_factory() as session:
            result = await session.execute(
                sa.select(EnrichmentCacheModel).where(EnrichmentCacheModel.cache_key == cache_key)
            )
            existing = result.scalar_one_or_none()
            
            if existing:
                existing.enriched_metadata = enrichment_result.get("metadata", {})
                existing.model_used = enrichment_result.get("model_used")
                existing.accessed_at = utc_now_naive()
                existing.access_count += 1
                existing.expires_at = utc_now_naive() + timedelta(days=self.ttl_days)
            else:
                session.add(EnrichmentCacheModel(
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
                ))
            await session.commit()

    def get_stats(self) -> dict[str, Any]:
        """Get cache statistics."""
        total = self.stats["redis_hits"] + self.stats["postgres_hits"] + self.stats["misses"]
        hits = self.stats["redis_hits"] + self.stats["postgres_hits"]
        return {
            **self.stats,
            "total_requests": total,
            "hit_rate_pct": round((hits / total * 100) if total > 0 else 0.0, 2),
            "redis_enabled": bool(self.redis),
            "postgres_enabled": bool(self.db),
        }




