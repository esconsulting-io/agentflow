from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


def update() -> bool:
    logger.warning("row not found", event="attachment.update_part.not_found")
    return False


def invalidate() -> None:
    # "invalidation_failed" is a real failure, not a validation failure.
    logger.error("cache invalidation failed", event="integration.cache_invalidation_failed")
