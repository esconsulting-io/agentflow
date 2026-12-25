from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


def emit(metric) -> None:
    try:
        metric.send()
    except Exception:  # noqa: BLE001 — metrics are best-effort
        logger.warning("metric failed", event="metrics.emit.failed", exc_info=True)
