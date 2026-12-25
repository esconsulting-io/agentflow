from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


def poll(tenant: str) -> None:
    logger.warning(f"Tenant {tenant} poll timed out")  # expect: OBS-2/warning-event
