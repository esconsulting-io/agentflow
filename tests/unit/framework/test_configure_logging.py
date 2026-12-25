"""CQ-054: third-party and stdlib loggers reach a root handler that uses the framework's JSON formatter."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from io import StringIO
import json
import logging

from agentflow_core.observability.enhanced_logger import EnhancedJSONFormatter, configure_logging


@contextmanager
def bare_root() -> Iterator[logging.Logger]:
    """The root logger with no handlers, as a process sees it before any logging is configured.

    Entered inside the test body: pytest attaches its capture handler to the root for the call phase.
    """
    root = logging.getLogger()
    saved = root.handlers[:]
    root.handlers = []
    try:
        yield root
    finally:
        root.handlers = saved


def test_configure_logging_gives_a_bare_root_one_json_handler() -> None:
    with bare_root() as root:
        level = root.level

        configure_logging()
        configure_logging()

        (handler,) = root.handlers
        assert isinstance(handler, logging.StreamHandler)
        assert isinstance(handler.formatter, EnhancedJSONFormatter)
        assert root.level == level


def test_configure_logging_leaves_an_already_configured_root_alone() -> None:
    with bare_root() as root:
        existing = logging.NullHandler()
        root.addHandler(existing)

        configure_logging()

        assert root.handlers == [existing]


def test_third_party_records_render_as_redacted_json() -> None:
    with bare_root() as root:
        configure_logging()
        (handler,) = root.handlers
        assert isinstance(handler, logging.StreamHandler)
        stream = StringIO()
        handler.setStream(stream)

        logging.getLogger("some.third_party").warning("retrying with api_key=sk-third-party-secret")

        record = json.loads(stream.getvalue())
        assert record["logger"] == "some.third_party"
        assert record["level"] == "WARNING"
        assert "sk-third-party-secret" not in record["message"]
