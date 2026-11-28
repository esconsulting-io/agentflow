from __future__ import annotations

from collections.abc import Callable
from io import StringIO
import json
import logging

import pytest

from framework.logging.enhanced_logger import EnhancedJSONFormatter, EnhancedLogger

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_METHODS = ("debug", "info", "warning", "error", "critical", "exception", "log")


def _json_logger(name: str) -> tuple[EnhancedLogger, StringIO]:
    output = StringIO()
    sink = logging.StreamHandler(output)
    sink.setFormatter(EnhancedJSONFormatter())
    stdlib_logger = logging.getLogger(name)
    stdlib_logger.handlers = [sink]
    stdlib_logger.propagate = False
    return EnhancedLogger(name, level=logging.DEBUG), output


def _emitter(logger: EnhancedLogger, method: str) -> Callable[..., None]:
    emit = getattr(logger, method)
    if method == "log":
        return lambda *args, **kwargs: emit(logging.WARNING, *args, **kwargs)
    return emit


@pytest.mark.parametrize("method", _METHODS)
def test_stdlib_style_arguments_fail_instead_of_being_relabeled_or_dropped(method: str) -> None:
    logger, output = _json_logger(f"test-enhanced-context-reject-{method}")
    emit = _emitter(logger, method)

    with pytest.raises(TypeError):
        emit("Replacing prompt block '%s'", "intro")
    with pytest.raises(TypeError):
        emit("Queued background task cancelled", extra={"task_id": "task-1"})

    assert output.getvalue() == ""


@pytest.mark.parametrize("method", _METHODS)
def test_every_level_emits_named_context_and_requested_traceback(method: str) -> None:
    logger, output = _json_logger(f"test-enhanced-context-emit-{method}")
    emit = _emitter(logger, method)

    try:
        raise RuntimeError("provider unavailable")
    except RuntimeError:
        kwargs = {} if method == "exception" else {"exc_info": True}
        emit(
            "Background task failed",
            event="task.failed",
            data={"task_id": "task-1"},
            conversation_id="conversation-1",
            message_id="message-1",
            call_id="call-1",
            **kwargs,
        )

    record = json.loads(output.getvalue())
    assert record["message"] == "Background task failed"
    assert record["event"] == "task.failed"
    assert record["data"] == {"task_id": "task-1"}
    assert (record["conversation_id"], record["message_id"], record["call_id"]) == (
        "conversation-1",
        "message-1",
        "call-1",
    )
    assert "RuntimeError: provider unavailable" in record["exception"]
