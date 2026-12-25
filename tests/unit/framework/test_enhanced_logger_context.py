from __future__ import annotations

from collections.abc import Callable
from io import StringIO
import json
import logging

import pytest

from agentflow_core.observability.enhanced_logger import EnhancedJSONFormatter, EnhancedLogger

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


@pytest.mark.parametrize("method", ("error", "critical", "exception"))
def test_traceback_defaults_never_render_nonetype_outside_a_handler(method: str) -> None:
    """CQ-053: error()/critical()/exception() outside ``except`` used to print ``NoneType: None``."""
    logger, output = _json_logger(f"test-enhanced-no-handler-{method}")

    getattr(logger, method)("Budget lookup returned nothing")

    record = json.loads(output.getvalue())
    assert "exception" not in record
    assert "NoneType" not in output.getvalue()


@pytest.mark.parametrize("method", ("error", "critical"))
def test_error_and_critical_still_attach_the_handled_traceback_by_default(method: str) -> None:
    logger, output = _json_logger(f"test-enhanced-default-traceback-{method}")

    try:
        raise RuntimeError("provider unavailable")
    except RuntimeError:
        getattr(logger, method)("Provider call failed")

    record = json.loads(output.getvalue())
    assert "RuntimeError: provider unavailable" in record["exception"]


def test_explicit_exception_instance_is_reported_outside_its_handler() -> None:
    logger, output = _json_logger("test-enhanced-explicit-exception")
    try:
        raise ValueError("bad row")
    except ValueError as exc:
        captured = exc

    logger.error("Row rejected", exc_info=captured)

    assert "ValueError: bad row" in json.loads(output.getvalue())["exception"]


def test_formatter_skips_an_empty_exc_info_tuple_from_a_stdlib_logger() -> None:
    record = logging.LogRecord("stdlib", logging.ERROR, __file__, 1, "boom", None, (None, None, None))

    rendered = json.loads(EnhancedJSONFormatter().format(record))

    assert "exception" not in rendered
