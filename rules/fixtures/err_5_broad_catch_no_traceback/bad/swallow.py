from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


def emit(metric) -> None:
    try:
        metric.send()
    except Exception:  # expect: ERR-5/broad-catch-no-traceback
        logger.warning("metric failed", event="metrics.emit.failed")
