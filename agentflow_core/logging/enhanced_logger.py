"""Configure standard logging and maintain request context for structured handlers."""

from collections.abc import Callable
from contextvars import ContextVar
import logging

# Context variables for request tracking
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
agent_var: ContextVar[str | None] = ContextVar("agent", default=None)
tool_var: ContextVar[str | None] = ContextVar("tool", default=None)
conversation_id_var: ContextVar[str | None] = ContextVar("conversation_id", default=None)
message_id_var: ContextVar[str | None] = ContextVar("message_id", default=None)
call_id_var: ContextVar[str | None] = ContextVar("call_id", default=None)


def configure_root(formatter: Callable[[], logging.Formatter]) -> None:
    """Preserve existing handlers, including pytest capture and host application logging."""
    root = logging.getLogger()
    if root.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(formatter())
    root.addHandler(handler)


def configured_logger(
    name: str,
    *,
    level: int,
    configure: bool,
    formatter: Callable[[], logging.Formatter],
    extra_handler: Callable[[], logging.Handler | None],
) -> logging.Logger:
    """Named children inherit the framework logger's level and handlers."""
    logger = logging.getLogger(name)
    if not configure:
        return logger
    logger.setLevel(level)
    if not logger.handlers:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter())
        logger.addHandler(console_handler)
        logger.propagate = False
        extra = extra_handler()
        if extra is not None:
            logger.addHandler(extra)
    return logger
