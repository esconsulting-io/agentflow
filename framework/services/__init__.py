"""
Services module for the framework.

Note: EnrichmentService and EnrichmentCache are NOT exported here to avoid
circular imports. Import them directly when needed:
    from framework.services.enrichment_service import EnrichmentService
    from framework.services.enrichment_cache import EnrichmentCache
"""

from framework.services.service_registry import ServiceRegistry

__all__ = ["ServiceRegistry"]
