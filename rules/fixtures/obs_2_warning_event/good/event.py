from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


def poll(tenant: str) -> None:
    logger.warning("Tenant poll timed out", event="scheduler.poll.timeout", data={"tenant": tenant})
    logger.info("Polled")
