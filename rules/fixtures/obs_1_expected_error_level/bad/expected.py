from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()


def update() -> bool:
    logger.error("row not found", event="attachment.update_part.not_found")  # expect: OBS-1/expected-error-level
    return False


def validate() -> None:
    logger.critical("bad args", event="tool.parameter_validation_failed")  # expect: OBS-1/expected-error-level
