from __future__ import annotations

import atexit
import contextlib
from contextvars import ContextVar
from dataclasses import asdict
from datetime import datetime, timezone
import json
import logging
from queue import Empty, Full, Queue
import sys
import threading
from types import TracebackType
from typing import Any, TypeGuard

import pydantic
import requests

from config import environment as envvars
from framework.observability.backend import observability_backend
from framework.security.redaction import redact_text, redact_value


# Define log event types for filtering
class LogEventType:
    # Agent events
    AGENT_START = "agent_start"
    AGENT_END = "agent_end"
    AGENT_ERROR = "agent_error"

    # Tool events
    TOOL_START = "tool_start"
    TOOL_END = "tool_end"
    TOOL_ERROR = "tool_error"

    # Sub-agent events (for tools that call other agents)
    SUB_AGENT_START = "sub_agent_start"
    SUB_AGENT_END = "sub_agent_end"
    SUB_AGENT_ERROR = "sub_agent_error"

    # LLM events
    LLM_REQUEST = "llm_request"
    LLM_RESPONSE = "llm_response"
    LLM_ERROR = "llm_error"

    # System events
    SYSTEM_INFO = "system_info"
    SYSTEM_WARNING = "system_warning"
    SYSTEM_ERROR = "system_error"

    # Request events
    REQUEST_START = "request_start"
    REQUEST_END = "request_end"
    REQUEST_ERROR = "request_error"

    AGENT_CALL_START = "agent_call_start"
    AGENT_CALL_END = "agent_call_end"


# Context variables for request tracking
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
agent_var: ContextVar[str | None] = ContextVar("agent", default=None)
tool_var: ContextVar[str | None] = ContextVar("tool", default=None)
conversation_id_var: ContextVar[str | None] = ContextVar("conversation_id", default=None)
message_id_var: ContextVar[str | None] = ContextVar("message_id", default=None)
call_id_var: ContextVar[str | None] = ContextVar("call_id", default=None)


def _trace_correlation_fields() -> dict[str, str]:
    correlate = observability_backend().log_correlation
    return correlate() if correlate is not None else {}


def _effective_exc_info(exc_info: Any) -> Any:
    """``exc_info=True`` outside an ``except`` block has no exception to report: stdlib would render
    ``NoneType: None``. Resolve it against the exception being handled, or drop it."""
    if exc_info is True:
        return True if sys.exc_info()[0] is not None else None
    if isinstance(exc_info, tuple) and (not exc_info or exc_info[0] is None):
        return None
    return exc_info


def _reportable_exc_info(
    exc_info: Any,
) -> TypeGuard[tuple[type[BaseException], BaseException, TracebackType | None]]:
    """A record's ``exc_info`` is worth rendering only when it carries an exception type."""
    return isinstance(exc_info, tuple) and bool(exc_info) and exc_info[0] is not None


def _redact_for_logging(value: Any, *, _depth: int = 0) -> Any:
    """Best-effort recursive redaction for values emitted to logs."""
    if isinstance(value, (bytes, bytearray)):
        return f"<bytes of len {len(value)}>"
    return redact_value(value, max_depth=8, max_items=100, max_string=4096, _depth=_depth)


# EnhancedLogger._log redacts the message and structured context before the stdlib sink and stamps the record with
# this private sentinel, so formatters and handlers do not redact the same values again. Only this object counts:
# a record from any other logger, or one whose ``extra`` merely names the attribute, is redacted in the sink as before.
_REDACTED_AT_SOURCE = object()
_SOURCE_REDACTION_ATTR = "_agentflow_redacted_at_source"


def _sink_redact(record: logging.LogRecord, value: Any) -> Any:
    """Redact ``value`` for output unless ``record`` came from EnhancedLogger, which already redacted it."""
    if getattr(record, _SOURCE_REDACTION_ATTR, None) is _REDACTED_AT_SOURCE:
        return value
    return _redact_for_logging(value)


# A formatted traceback ends with the frame that raised and the exception line, so a bound that kept only the head
# (as the 4,096-char string bound does) dropped exactly the part that explains the error. Tracebacks get a larger
# bound and keep their head and their tail.
_TRACEBACK_MAX_CHARS = 16_384
_TRACEBACK_HEAD_CHARS = 2_048


def _redact_traceback(text: str) -> str:
    """Redact a formatted traceback, then bound it to its head and tail (CQ-121)."""
    redacted = redact_text(text, max_chars=sys.maxsize)
    if len(redacted) <= _TRACEBACK_MAX_CHARS:
        return redacted
    tail_chars = _TRACEBACK_MAX_CHARS - _TRACEBACK_HEAD_CHARS - len(f"\n...<truncated {len(redacted)} chars>...\n")
    omitted = len(redacted) - _TRACEBACK_HEAD_CHARS - tail_chars
    head, tail = redacted[:_TRACEBACK_HEAD_CHARS], redacted[len(redacted) - tail_chars :]
    return f"{head}\n...<truncated {omitted} chars>...\n{tail}"


def json_serialize_default(obj):
    """Default serializer for JSON encoding that handles special objects."""
    if isinstance(obj, bytes):
        try:
            return obj.decode("utf-8")
        except UnicodeDecodeError:
            return f"<bytes of len {len(obj)}>"
    # Handle dataclasses (like MessageChunk) before Pydantic models
    if hasattr(obj, "__dataclass_fields__"):
        try:
            return asdict(obj)
        except (json.JSONDecodeError, KeyError, TypeError):
            pass
    if isinstance(obj, pydantic.BaseModel):
        try:
            return obj.model_dump(mode="json")
        except (ValueError, TypeError, RuntimeError):
            pass
    if isinstance(obj, datetime):
        return obj.isoformat()
    try:
        return repr(obj)
    except (ValueError, TypeError, RuntimeError):
        return f"<unserializable object type {type(obj).__name__}>"


class EnhancedJSONFormatter(logging.Formatter):
    """Formatter that outputs JSON strings after parsing the log record."""

    def format(self, record):
        log_timestamp = datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat()

        log_data = {
            "timestamp": log_timestamp,
            "level": record.levelname,
            "logger": record.name,
            "message": _sink_redact(record, record.getMessage()),
            "module": record.module,
            "function": record.funcName,
            "line": record.lineno,
        }

        conversation_id = getattr(record, "conversation_id", conversation_id_var.get(None))
        message_id = getattr(record, "message_id", message_id_var.get(None))
        call_id = getattr(record, "call_id", call_id_var.get(None))
        agent = getattr(record, "agent", agent_var.get(None))
        tool = getattr(record, "tool", tool_var.get(None))

        if conversation_id:
            log_data["conversation_id"] = conversation_id
        if message_id:
            log_data["message_id"] = message_id
        if call_id:
            log_data["call_id"] = call_id
        if agent:
            log_data["agent"] = agent
        if tool:
            log_data["tool"] = tool

        event = getattr(record, "event", None)
        if event:
            log_data["event"] = event

        data = getattr(record, "data", None)
        if data:
            log_data["data"] = _sink_redact(record, data)
            if isinstance(data, dict) and "call_id" in data and not log_data.get("call_id"):
                log_data["call_id"] = data["call_id"]

        # Include request_id from ContextVar if set
        rid = request_id_var.get(None)
        if rid:
            log_data["request_id"] = rid

        # DataDog log-trace correlation fields
        log_data.update(_trace_correlation_fields())

        if _reportable_exc_info(record.exc_info):
            log_data["exception"] = _redact_traceback(self.formatException(record.exc_info))

        try:
            # ensure_ascii=False keeps non-ASCII characters (em-dashes,
            # curly quotes, emoji) readable in console/stderr output
            # instead of escaping them as \uXXXX. The output is still
            # valid JSON per RFC 8259, which mandates UTF-8.
            return json.dumps(log_data, default=json_serialize_default, ensure_ascii=False)
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            fallback_log = log_data.copy()
            fallback_log["logging_error"] = f"Failed to dump log record to JSON: {e}"
            fallback_log["message"] = _sink_redact(record, record.getMessage())
            if "data" in fallback_log:
                fallback_log["data"] = f"<data serialization failed: {type(fallback_log.get('data'))}>"
            return json.dumps(fallback_log, default=str, ensure_ascii=False)


class DatadogHandler(logging.Handler):
    """Log handler that ships JSON logs to Datadog's HTTP intake endpoint.

    Batches logs and sends them asynchronously to minimize performance impact.
    Mirrors the approach used by the TypeScript API's Winston HTTP transport.
    """

    _SITES = frozenset(
        {
            "datadoghq.com",
            "datadoghq.eu",
            "us3.datadoghq.com",
            "us5.datadoghq.com",
            "ap1.datadoghq.com",
            "ap2.datadoghq.com",
            "uk1.datadoghq.com",
            "ddog-gov.com",
            "us2.ddog-gov.com",
        }
    )

    def __init__(
        self,
        api_key: str,
        env: str = "development",
        batch_size: int = 10,
        flush_interval: float = 5.0,
    ):
        site = envvars.DD_SITE.get("datadoghq.com")
        if site not in self._SITES:
            raise ValueError("DD_SITE must identify a supported Datadog intake site")
        super().__init__()
        self._intake_url = f"https://http-intake.logs.{site}/api/v2/logs"
        self._api_key = api_key
        self._env = env
        self._batch_size = batch_size
        self._flush_interval = flush_interval

        self._queue: Queue[dict] = Queue(maxsize=10_000)
        self._shutdown = threading.Event()

        self._flush_thread = threading.Thread(target=self._flush_loop, daemon=True)
        self._flush_thread.start()
        atexit.register(self.close)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            log_entry = self._format_record(record)
            self._queue.put_nowait(log_entry)
        except Full:
            self._count_dropped(1, reason="queue_full")
        except (ValueError, TypeError, RuntimeError):
            self.handleError(record)

    @staticmethod
    def _get_tenant() -> str | None:
        """Read the current tenant from the database connection ContextVar."""
        try:
            from framework.database.connection import (  # noqa: PLC0415  # LAYER-1: cold-load cycle via config.settings (see below)
                get_current_tenant,
            )

            return get_current_tenant()
        # ImportError: config.settings emits a log at module-init time; if that
        # happens while framework.database.connection is mid-import (cold-load
        # cycle via postgresql.py → agent_models.py → settings.py → logger),
        # get_current_tenant isn't bound yet. Fail safe instead of crashing
        # the caller's import.
        except (ValueError, TypeError, RuntimeError, ImportError):
            return None

    def _format_record(self, record: logging.LogRecord) -> dict:
        """Convert a LogRecord into a Datadog-compatible JSON dict."""
        entry: dict[str, Any] = {
            "message": _sink_redact(record, record.getMessage()),
            "level": record.levelname,
            "logger": record.name,
            "module": record.module,
            "function": record.funcName,
            "line": record.lineno,
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "ddsource": "python",
            "service": envvars.DD_SERVICE.get("agentflow"),
            "env": self._env,
        }

        tenant = self._get_tenant()
        if tenant:
            entry["tenant"] = tenant

        # Carry over structured fields set by EnhancedLogger
        for attr in ("event", "agent", "tool", "conversation_id", "message_id", "call_id"):
            val = getattr(record, attr, None)
            if val is not None:
                entry[attr] = val

        data = getattr(record, "data", None)
        if data:
            entry["data"] = _sink_redact(record, data)

        if _reportable_exc_info(record.exc_info):
            entry["error"] = {
                "kind": str(record.exc_info[0]),
                "message": _redact_for_logging(str(record.exc_info[1])),
                "stack": _redact_traceback(
                    self.format(record) if self.formatter else logging.Formatter().formatException(record.exc_info)
                ),
            }

        return entry

    def _flush_loop(self) -> None:
        """Background thread that flushes batched logs to Datadog."""
        while not self._shutdown.is_set():
            self._shutdown.wait(timeout=self._flush_interval)
            self._flush()

    @staticmethod
    def _count_dropped(count: int, *, reason: str) -> None:
        # A logging handler cannot report its own delivery failures through the logger.
        with contextlib.suppress(Exception):
            from framework.observability.metrics import (  # noqa: PLC0415  # LAYER-1: cycle via framework.observability.metrics
                MetricsClient,
            )

            MetricsClient.get().increment("logs.dropped", value=count, tags=[f"reason:{reason}"], include_tenant=False)

    def _flush(self) -> None:
        batch: list[dict] = []
        while len(batch) < self._batch_size * 10:
            try:
                batch.append(self._queue.get_nowait())
            except Empty:
                break
        if not batch:
            return

        headers = {
            "Content-Type": "application/json",
            "DD-API-KEY": self._api_key,
        }
        try:
            response = requests.post(
                self._intake_url,
                headers=headers,
                data=json.dumps(batch, default=json_serialize_default, ensure_ascii=False).encode("utf-8"),
                timeout=10,
                allow_redirects=False,
            )
            if not 200 <= response.status_code < 300:
                self._count_dropped(len(batch), reason="intake_rejected")
        except (requests.RequestException, ValueError, TypeError):
            self._count_dropped(len(batch), reason="delivery_failed")

    def close(self) -> None:
        self._shutdown.set()
        while not self._queue.empty():
            self._flush()
        super().close()


class EnhancedLogger:
    """
    Enhanced logger that combines standard Python logging with structured logging
    and context tracking capabilities.
    """

    def __init__(self, name: str = "enhanced_logger", level: int = logging.WARNING, *, configure: bool = True):
        self.logger = logging.getLogger(name)
        self.name = name
        self.min_level = level
        if not configure:
            # A named child (get_logger(name)): no level or handlers of its own, so records propagate to the
            # framework logger, which filters by its level and owns the console and Datadog handlers.
            return
        self.logger.setLevel(self.min_level)

        if not self.logger.handlers:
            formatter = EnhancedJSONFormatter()
            console_handler = logging.StreamHandler()
            console_handler.setFormatter(formatter)
            self.logger.addHandler(console_handler)
            self.logger.propagate = False

            # Add Datadog handler when API key is configured
            dd_api_key = envvars.DATADOG_API_KEY.get()
            if dd_api_key:
                dd_handler = DatadogHandler(
                    api_key=dd_api_key,
                    env=envvars.DD_ENV.get(envvars.ENVIRONMENT.get("dev")),
                )
                self.logger.addHandler(dd_handler)

    def set_verbosity(self, level: int | str):
        """Set the minimum log level for the logger."""
        numeric_level = logging.getLevelNamesMapping().get(level.upper()) if isinstance(level, str) else level

        if not isinstance(numeric_level, int):
            # Use getLevelName for int -> str conversion
            self.warning(
                f"Invalid log level provided: {level}. Keeping previous level: {logging.getLevelName(self.min_level)}",
                event="logging.level.invalid",
            )
            return
        self.min_level = numeric_level
        self.logger.setLevel(self.min_level)

    def _log(
        self,
        level: int,
        msg: str,
        *,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        agent: str | None = None,
        tool: str | None = None,
        exc_info: Any = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        call_id: str | None = None,
    ) -> None:
        """Internal logging method with context."""
        if not self.logger.isEnabledFor(level):
            return

        log_agent = agent or agent_var.get(None)
        log_tool = tool or tool_var.get(None)

        extra_context = {
            "event": event,
            "data": data,
            "agent": log_agent,
            "tool": log_tool,
            "conversation_id": conversation_id or conversation_id_var.get(None),
            "message_id": message_id or message_id_var.get(None),
            "call_id": call_id or call_id_var.get(None),
        }
        extra_context = _redact_for_logging({k: v for k, v in extra_context.items() if v is not None})
        extra_context[_SOURCE_REDACTION_ATTR] = _REDACTED_AT_SOURCE
        safe_message = _redact_for_logging(msg)

        self.logger.log(
            level,
            safe_message,
            exc_info=_effective_exc_info(exc_info),
            extra=extra_context,
            # 1 is _log, 2 the public method (info, error, ...), 3 the code that called it.
            stacklevel=3,
        )

    def debug(
        self,
        msg: str,
        *,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        agent: str | None = None,
        tool: str | None = None,
        exc_info: Any = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        call_id: str | None = None,
    ) -> None:
        """Log a debug message."""
        self._log(
            logging.DEBUG,
            msg,
            exc_info=exc_info,
            event=event,
            data=data,
            agent=agent,
            tool=tool,
            conversation_id=conversation_id,
            message_id=message_id,
            call_id=call_id,
        )

    def info(
        self,
        msg: str,
        *,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        agent: str | None = None,
        tool: str | None = None,
        exc_info: Any = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        call_id: str | None = None,
    ) -> None:
        """Log an info message."""
        self._log(
            logging.INFO,
            msg,
            exc_info=exc_info,
            event=event,
            data=data,
            agent=agent,
            tool=tool,
            conversation_id=conversation_id,
            message_id=message_id,
            call_id=call_id,
        )

    def warning(
        self,
        msg: str,
        *,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        agent: str | None = None,
        tool: str | None = None,
        exc_info: Any = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        call_id: str | None = None,
    ) -> None:
        """Log a warning message."""
        self._log(
            logging.WARNING,
            msg,
            exc_info=exc_info,
            event=event,
            data=data,
            agent=agent,
            tool=tool,
            conversation_id=conversation_id,
            message_id=message_id,
            call_id=call_id,
        )

    def error(
        self,
        msg: str,
        *,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        agent: str | None = None,
        tool: str | None = None,
        exc_info: Any = True,
        conversation_id: str | None = None,
        message_id: str | None = None,
        call_id: str | None = None,
    ) -> None:
        """Log an error message."""
        self._log(
            logging.ERROR,
            msg,
            exc_info=exc_info,
            event=event,
            data=data,
            agent=agent,
            tool=tool,
            conversation_id=conversation_id,
            message_id=message_id,
            call_id=call_id,
        )

    def critical(
        self,
        msg: str,
        *,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        agent: str | None = None,
        tool: str | None = None,
        exc_info: Any = True,
        conversation_id: str | None = None,
        message_id: str | None = None,
        call_id: str | None = None,
    ) -> None:
        """Log a critical message."""
        self._log(
            logging.CRITICAL,
            msg,
            exc_info=exc_info,
            event=event,
            data=data,
            agent=agent,
            tool=tool,
            conversation_id=conversation_id,
            message_id=message_id,
            call_id=call_id,
        )

    def exception(
        self,
        msg: str,
        *,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        agent: str | None = None,
        tool: str | None = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        call_id: str | None = None,
    ) -> None:
        """Log an exception message."""
        self._log(
            logging.ERROR,
            msg,
            exc_info=True,
            event=event,
            data=data,
            agent=agent,
            tool=tool,
            conversation_id=conversation_id,
            message_id=message_id,
            call_id=call_id,
        )

    def log(
        self,
        level: int,
        msg: str,
        *,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        agent: str | None = None,
        tool: str | None = None,
        exc_info: Any = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        call_id: str | None = None,
    ) -> None:
        """Log a message at the specified level."""
        self._log(
            level,
            msg,
            exc_info=exc_info,
            event=event,
            data=data,
            agent=agent,
            tool=tool,
            conversation_id=conversation_id,
            message_id=message_id,
            call_id=call_id,
        )


FRAMEWORK_LOGGER_NAME = "agent_framework"


class _Loggers:
    """The framework EnhancedLogger (created by the first ``get_logger`` call) and its named children, by name."""

    __slots__ = ("framework", "named")

    def __init__(self) -> None:
        self.framework: EnhancedLogger | None = None
        self.named: dict[str, EnhancedLogger] = {}


_loggers = _Loggers()


def configure_logging() -> None:
    """Give the stdlib root logger the framework's JSON formatter (CQ-054).

    Third-party and stdlib loggers propagate to the root logger. Before this, the root got its handler from an implicit
    ``logging.basicConfig()`` (the first root-level ``logging.info`` call), so their records went to stderr as plain,
    unredacted text. This keeps basicConfig's contract (stderr; only when the root has no handlers yet, so pytest's
    capture or an application's own logging config wins; the root level is left as is) and swaps the format for the
    redacting JSON formatter the framework logger uses.
    """
    root = logging.getLogger()
    if root.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(EnhancedJSONFormatter())
    root.addHandler(handler)


def get_logger(name: str | None = None) -> EnhancedLogger:
    """Return the framework logger, or with ``name`` (pass ``__name__``) its child ``agent_framework.<name>``.

    A child has no handlers or level of its own: its records reach the framework logger's console and Datadog handlers,
    obey its level (``set_verbosity``), and carry the child's name in the ``logger`` field.
    """
    framework = _loggers.framework
    if framework is None:
        configure_logging()
        framework = _loggers.framework = EnhancedLogger(FRAMEWORK_LOGGER_NAME, level=logging.INFO)
    if name is None or name == FRAMEWORK_LOGGER_NAME:
        return framework
    logger = _loggers.named.get(name)
    if logger is None:
        child = EnhancedLogger(f"{FRAMEWORK_LOGGER_NAME}.{name}", configure=False)
        logger = _loggers.named.setdefault(name, child)
    return logger
