from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


def save(row) -> None:
    try:
        row.save()
    except Exception:
        logger.error("save failed", event="row.save.failed")  # expect: OBS-1/log-and-reraise
        raise
