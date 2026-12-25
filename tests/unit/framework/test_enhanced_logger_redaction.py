from __future__ import annotations

import json
import logging
import sys
from unittest.mock import Mock

import pytest

from agentflow_core.observability import enhanced_logger
from agentflow_core.observability.enhanced_logger import (
    DatadogHandler,
    EnhancedJSONFormatter,
    EnhancedLogger,
    _redact_for_logging,
)


@pytest.mark.protected_behavior("security-0304")
def test_redact_for_logging_masks_nested_secret_values() -> None:
    payload = _redact_for_logging(
        {
            "api_key": "sk-live",
            "openai_api_key": "sk-live-prefixed",
            "githubAccessToken": "ghp_secret",
            "nested": {"Authorization": "Bearer abc.def", "safe": "ok"},
            "message": "token=abc123 and password: hunter2",
            "usage": {"prompt_tokens": 12, "estimated_tokens": 34},
        }
    )

    assert payload["api_key"] == "[REDACTED]"
    assert payload["openai_api_key"] == "[REDACTED]"
    assert payload["githubAccessToken"] == "[REDACTED]"
    assert payload["nested"]["Authorization"] == "[REDACTED]"
    assert payload["nested"]["safe"] == "ok"
    assert payload["usage"] == {"prompt_tokens": 12, "estimated_tokens": 34}
    assert "abc123" not in payload["message"]
    assert "hunter2" not in payload["message"]


@pytest.mark.protected_behavior("security-0303")
def test_json_formatter_redacts_message_data_and_exception_text() -> None:
    formatter = EnhancedJSONFormatter()
    try:
        raise RuntimeError("provider rejected api_key=sk-secret")
    except RuntimeError:
        exc_info = sys.exc_info()
        record = logging.getLogger("test").makeRecord(
            "test",
            logging.ERROR,
            __file__,
            10,
            "failed with Authorization: Bearer raw-token",
            args=(),
            exc_info=exc_info,
            extra={"data": {"token": "raw-token", "safe": "ok"}},
        )

    rendered = json.loads(formatter.format(record))
    assert "raw-token" not in json.dumps(rendered)
    assert "sk-secret" not in json.dumps(rendered)
    assert rendered["data"]["token"] == "[REDACTED]"
    assert rendered["data"]["safe"] == "ok"


@pytest.mark.protected_behavior("security-0301")
def test_datadog_handler_redacts_record_payload_without_network() -> None:
    handler = DatadogHandler(api_key="dd-key")
    try:
        record = logging.getLogger("test").makeRecord(
            "test",
            logging.INFO,
            __file__,
            10,
            "saving secret=raw-secret",
            args=(),
            exc_info=None,
            extra={"data": {"password": "raw-password"}},
        )
        entry = handler._format_record(record)
    finally:
        handler.close()

    assert "raw-secret" not in json.dumps(entry)
    assert "raw-password" not in json.dumps(entry)
    assert entry["data"]["password"] == "[REDACTED]"


def test_direct_log_intake_uses_site_and_counts_rejected_batch(monkeypatch):
    from agentflow_core.observability.metrics import MetricsClient

    monkeypatch.setenv("DD_SITE", "datadoghq.eu")
    send = Mock(return_value=Mock(status_code=429))
    metrics = Mock()
    monkeypatch.setattr("agentflow_core.observability.enhanced_logger.requests.post", send)
    monkeypatch.setattr(MetricsClient, "get", lambda: metrics)
    handler = DatadogHandler(api_key="test-key", flush_interval=60)
    try:
        for message in ("first", "second"):
            handler.emit(logging.makeLogRecord({"msg": message}))
        handler._flush()
        assert send.call_args.args[0] == "https://http-intake.logs.datadoghq.eu/api/v2/logs"
        metrics.increment.assert_called_once_with(
            "logs.dropped", value=2, tags=["reason:intake_rejected"], include_tenant=False
        )
    finally:
        handler.close()


@pytest.mark.protected_behavior("security-0302")
def test_enhanced_logger_redacts_message_and_structured_context_before_stdlib_sink() -> None:
    logger = EnhancedLogger(name="test-enhanced-logger-redaction", level=logging.INFO)
    logger.logger.log = Mock()

    logger.info(
        "provider failed: api_key=plaintext-secret",
        event="provider.failure",
        data={"password": "plaintext-password", "attempt": 2},
    )

    logger.logger.log.assert_called_once()
    args, kwargs = logger.logger.log.call_args
    assert args == (logging.INFO, "provider failed: api_key=[REDACTED]")
    assert kwargs["extra"] == {
        "event": "provider.failure",
        "data": {"password": "[REDACTED]", "attempt": 2},
        enhanced_logger._SOURCE_REDACTION_ATTR: enhanced_logger._REDACTED_AT_SOURCE,
    }
    assert "plaintext" not in repr(logger.logger.log.call_args)


def test_enhanced_logger_records_are_redacted_once_across_both_sinks(monkeypatch: pytest.MonkeyPatch) -> None:
    """CQ-120: _log redacts message and context once; the JSON formatter and Datadog handler do not redo it."""
    calls: list[object] = []
    real_redact_value = enhanced_logger.redact_value

    def counting_redact_value(value, **kwargs):
        calls.append(value)
        return real_redact_value(value, **kwargs)

    monkeypatch.setattr(enhanced_logger, "redact_value", counting_redact_value)
    logger = EnhancedLogger(name="test-enhanced-logger-redact-once", level=logging.INFO)
    records: list[logging.LogRecord] = []
    logger.logger.handlers = []
    capture = logging.Handler()
    capture.emit = records.append  # type: ignore[method-assign]
    logger.logger.addHandler(capture)

    logger.info("saving api_key=plaintext-secret", event="kb.save", data={"password": "plaintext-password"})
    (record,) = records
    assert len(calls) == 2  # the message and the structured context, both in _log

    rendered = json.loads(EnhancedJSONFormatter().format(record))
    handler = DatadogHandler(api_key="dd-key")
    try:
        entry = handler._format_record(record)
    finally:
        handler.close()

    assert len(calls) == 2
    for output in (rendered, entry):
        assert output["message"] == "saving api_key=[REDACTED]"
        assert output["data"] == {"password": "[REDACTED]"}
        assert "plaintext" not in json.dumps(output)


def test_sinks_still_redact_records_that_only_claim_source_redaction() -> None:
    record = logging.getLogger("test").makeRecord(
        "test",
        logging.INFO,
        __file__,
        10,
        "saving secret=raw-secret",
        args=(),
        exc_info=None,
        extra={"data": {"password": "raw-password"}, enhanced_logger._SOURCE_REDACTION_ATTR: True},
    )
    rendered = EnhancedJSONFormatter().format(record)
    handler = DatadogHandler(api_key="dd-key")
    try:
        entry = handler._format_record(record)
    finally:
        handler.close()

    assert "raw-secret" not in rendered
    assert "raw-password" not in rendered
    assert "raw-secret" not in json.dumps(entry)
    assert "raw-password" not in json.dumps(entry)


def test_sinks_redact_exception_text_of_enhanced_logger_records() -> None:
    logger = EnhancedLogger(name="test-enhanced-logger-redact-exception", level=logging.INFO)
    records: list[logging.LogRecord] = []
    logger.logger.handlers = []
    capture = logging.Handler()
    capture.emit = records.append  # type: ignore[method-assign]
    logger.logger.addHandler(capture)
    try:
        raise RuntimeError("provider rejected api_key=sk-secret")
    except RuntimeError:
        logger.error("provider call failed", exc_info=True)
    (record,) = records

    rendered = EnhancedJSONFormatter().format(record)
    handler = DatadogHandler(api_key="dd-key")
    try:
        entry = handler._format_record(record)
    finally:
        handler.close()

    assert "sk-secret" not in rendered
    assert "sk-secret" not in json.dumps(entry)


def _failure_text(secret: str) -> str:
    return f"provider rejected api_key={secret} in the innermost frame"


def _failure_record(secret: str, *, cause_chars: int) -> logging.LogRecord:
    """An ERROR record whose traceback is a long cause followed by the frame that raised the logged error."""

    def raise_final() -> None:
        try:
            raise ValueError("upstream payload: " + "y" * cause_chars)
        except ValueError as cause:
            raise RuntimeError(_failure_text(secret)) from cause

    try:
        raise_final()
    except RuntimeError:
        exc_info = sys.exc_info()
    return logging.getLogger("test").makeRecord(
        "test", logging.ERROR, __file__, 10, "call failed", args=(), exc_info=exc_info
    )


def test_long_tracebacks_keep_the_raising_frame_and_stay_bounded() -> None:
    """CQ-121: a traceback over the bound keeps its head and tail, so the raising frame and exception line survive."""
    record = _failure_record("sk-tail-secret", cause_chars=30_000)
    full = logging.Formatter().formatException(record.exc_info)
    assert len(full) > enhanced_logger._TRACEBACK_MAX_CHARS

    rendered = json.loads(EnhancedJSONFormatter().format(record))["exception"]
    handler = DatadogHandler(api_key="dd-key")
    try:
        stack = handler._format_record(record)["error"]["stack"]
    finally:
        handler.close()

    for text in (rendered, stack):
        assert len(text) <= enhanced_logger._TRACEBACK_MAX_CHARS
        assert text.startswith("Traceback (most recent call last):")
        assert "...<truncated " in text
        assert text.rstrip().endswith("RuntimeError: provider rejected api_key=[REDACTED] in the innermost frame")
        assert "raise RuntimeError(_failure_text(secret))" in text
        assert "sk-tail-secret" not in text


def test_short_tracebacks_are_redacted_but_not_truncated() -> None:
    record = _failure_record("sk-short-secret", cause_chars=100)
    full = logging.Formatter().formatException(record.exc_info)

    rendered = json.loads(EnhancedJSONFormatter().format(record))["exception"]

    assert "...<truncated " not in rendered
    assert "sk-short-secret" not in rendered
    assert rendered == full.replace("sk-short-secret", "[REDACTED]")
