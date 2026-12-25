"""CQ-056: named loggers, the caller's source location, and one framework level for every named logger."""

from __future__ import annotations

from collections.abc import Iterator
import inspect
from io import StringIO
import json
import logging

import pytest

from agentflow_core.observability.enhanced_logger import (
    FRAMEWORK_LOGGER_NAME,
    DatadogHandler,
    EnhancedJSONFormatter,
    EnhancedLogger,
    get_logger,
)

_METHODS = ("debug", "info", "warning", "error", "critical", "exception", "log")


@pytest.fixture
def framework_output() -> Iterator[StringIO]:
    """Render the framework logger's records as JSON lines, at DEBUG, restoring its handlers and level afterwards."""
    framework = get_logger()
    stdlib_logger = framework.logger
    saved = (list(stdlib_logger.handlers), stdlib_logger.level, framework.min_level)
    output = StringIO()
    sink = logging.StreamHandler(output)
    sink.setFormatter(EnhancedJSONFormatter())
    stdlib_logger.handlers = [sink]
    framework.set_verbosity(logging.DEBUG)
    try:
        yield output
    finally:
        stdlib_logger.handlers, framework.min_level = saved[0], saved[2]
        stdlib_logger.setLevel(saved[1])


def _records(output: StringIO) -> list[dict]:
    return [json.loads(line) for line in output.getvalue().splitlines()]


def _emit(logger: EnhancedLogger, method: str, message: str) -> None:
    if method == "log":
        logger.log(logging.WARNING, message)
    else:
        getattr(logger, method)(message)


def test_named_logger_is_a_cached_child_of_the_framework_logger() -> None:
    named = get_logger("framework.services.example")

    assert named is get_logger("framework.services.example")
    assert named.logger.name == f"{FRAMEWORK_LOGGER_NAME}.framework.services.example"
    assert named.logger.handlers == []
    assert named.logger.level == logging.NOTSET
    assert named.logger.propagate is True
    assert get_logger() is get_logger(FRAMEWORK_LOGGER_NAME)
    assert get_logger().logger.name == FRAMEWORK_LOGGER_NAME


def test_named_logger_records_reach_the_framework_handlers_with_their_name(framework_output: StringIO) -> None:
    get_logger("framework.services.example").info("named record", event="example.named")

    (record,) = _records(framework_output)
    assert record["logger"] == f"{FRAMEWORK_LOGGER_NAME}.framework.services.example"
    assert record["message"] == "named record"
    assert record["event"] == "example.named"


def test_framework_verbosity_governs_named_loggers(framework_output: StringIO) -> None:
    named = get_logger("framework.services.verbosity")
    get_logger().set_verbosity("WARNING")

    named.info("suppressed")
    named.warning("emitted")

    assert [record["message"] for record in _records(framework_output)] == ["emitted"]


@pytest.mark.parametrize("method", _METHODS)
@pytest.mark.parametrize("name", [None, "framework.services.location"])
def test_records_carry_the_calling_function_and_line(framework_output: StringIO, method: str, name: str | None) -> None:
    _emit(get_logger(name), method, "located")

    (record,) = _records(framework_output)
    source, first_line = inspect.getsourcelines(_emit)
    call = "logger.log(" if method == "log" else "getattr(logger, method)("
    expected_line = first_line + next(i for i, text in enumerate(source) if call in text)
    assert (record["module"], record["function"], record["line"]) == (
        "test_enhanced_logger_names",
        "_emit",
        expected_line,
    )


def test_records_point_at_the_direct_caller(framework_output: StringIO) -> None:
    get_logger("framework.services.direct").warning("direct")
    line = inspect.currentframe().f_lineno - 1  # type: ignore[union-attr]

    (record,) = _records(framework_output)
    assert record["function"] == "test_records_point_at_the_direct_caller"
    assert record["line"] == line


def test_datadog_entries_carry_the_source_location() -> None:
    record = logging.getLogger("test").makeRecord(
        "test", logging.INFO, "/srv/app/worker.py", 42, "m", (), None, func="run"
    )
    handler = DatadogHandler(api_key="dd-key")
    try:
        entry = handler._format_record(record)
    finally:
        handler.close()

    assert (entry["module"], entry["function"], entry["line"]) == ("worker", "run", 42)
