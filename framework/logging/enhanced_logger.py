from __future__ import annotations

import atexit
import contextlib
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import os
from queue import Empty, Full, Queue
import re
import threading
from typing import Any

import pydantic
import requests

# from framework.models import ToolResponse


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

_REDACTED = "[REDACTED]"
_SECRET_KEY_NAMES = frozenset(
    {
        "apikey",
        "api_key",
        "authorization",
        "bearer",
        "credential",
        "credentials",
        "password",
        "private_key",
        "secret",
        "token",
    }
)
_SECRET_KEY_SUFFIXES = (
    "apikey",
    "api_key",
    "credential",
    "password",
    "private_key",
    "secret",
    "token",
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)\b(api[_-]?key|authorization|bearer|credential|password|private[_-]?key|secret|token)"
    r"(\s*[:=]\s*)"
    r"((?:bearer\s+)?[^\s,;]+)"
)
_BEARER_VALUE_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")


def _is_secret_key(key: Any) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", str(key).lower()).strip("_")
    compact = normalized.replace("_", "")
    if normalized in _SECRET_KEY_NAMES or compact in _SECRET_KEY_NAMES:
        return True
    return any(normalized.endswith(f"_{suffix}") or compact.endswith(suffix) for suffix in _SECRET_KEY_SUFFIXES)


def _redact_string(value: str) -> str:
    redacted = _SECRET_ASSIGNMENT_RE.sub(lambda match: f"{match.group(1)}{match.group(2)}{_REDACTED}", value)
    return _BEARER_VALUE_RE.sub(f"Bearer {_REDACTED}", redacted)


def redact_for_logging(value: Any, *, _depth: int = 0) -> Any:
    """Best-effort recursive redaction for values emitted to logs."""
    if _depth > 8:
        return "<redaction depth exceeded>"
    if isinstance(value, str):
        return _redact_string(value)
    if isinstance(value, bytes):
        return f"<bytes of len {len(value)}>"
    if isinstance(value, dict):
        return {
            key: _REDACTED if _is_secret_key(key) else redact_for_logging(item, _depth=_depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_for_logging(item, _depth=_depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_for_logging(item, _depth=_depth + 1) for item in value)
    if isinstance(value, set):
        return {redact_for_logging(item, _depth=_depth + 1) for item in value}
    return value


def json_serialize_default(obj):
    """Default serializer for JSON encoding that handles special objects."""
    if isinstance(obj, bytes):
        try:
            return obj.decode("utf-8")
        except UnicodeDecodeError:
            return f"<bytes of len {len(obj)}>"
    # Handle dataclasses (like MessageChunk) before Pydantic models
    if hasattr(obj, "__dataclass_fields__"):
        from dataclasses import asdict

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
            "message": redact_for_logging(record.getMessage()),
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

        if hasattr(record, "event") and record.event:
            log_data["event"] = record.event

        if hasattr(record, "data") and record.data:
            log_data["data"] = redact_for_logging(record.data)
            if isinstance(record.data, dict) and "call_id" in record.data and not log_data.get("call_id"):
                log_data["call_id"] = record.data["call_id"]

        # Include request_id from ContextVar if set
        rid = request_id_var.get(None)
        if rid:
            log_data["request_id"] = rid

        # DataDog log-trace correlation fields
        try:
            import ddtrace
            from ddtrace.trace import tracer

            span = tracer.current_span()
            if span:
                log_data["dd.trace_id"] = str(span.trace_id)
                log_data["dd.span_id"] = str(span.span_id)
                log_data["dd.service"] = ddtrace.config.service or "agentflow"
                log_data["dd.env"] = ddtrace.config.env or ""
                log_data["dd.version"] = ddtrace.config.version or ""
        except ImportError:
            pass

        if record.exc_info:
            log_data["exception"] = redact_for_logging(self.formatException(record.exc_info))

        try:
            # ensure_ascii=False keeps non-ASCII characters (em-dashes,
            # curly quotes, emoji) readable in console/stderr output
            # instead of escaping them as \uXXXX. The output is still
            # valid JSON per RFC 8259, which mandates UTF-8.
            return json.dumps(log_data, default=json_serialize_default, ensure_ascii=False)
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            fallback_log = log_data.copy()
            fallback_log["logging_error"] = f"Failed to dump log record to JSON: {e}"
            fallback_log["message"] = record.getMessage()
            if "data" in fallback_log:
                fallback_log["data"] = f"<data serialization failed: {type(fallback_log.get('data'))}>"
            return json.dumps(fallback_log, default=str, ensure_ascii=False)


class DatadogHandler(logging.Handler):
    """Log handler that ships JSON logs to Datadog's HTTP intake endpoint.

    Batches logs and sends them asynchronously to minimize performance impact.
    Mirrors the approach used by the TypeScript API's Winston HTTP transport.
    """

    INTAKE_URL = "https://http-intake.logs.datadoghq.com/api/v2/logs"

    def __init__(
        self,
        api_key: str,
        env: str = "development",
        batch_size: int = 10,
        flush_interval: float = 5.0,
    ):
        super().__init__()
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
            pass  # Drop log rather than block or OOM
        except (ValueError, TypeError, RuntimeError):
            self.handleError(record)

    @staticmethod
    def _get_tenant() -> str | None:
        """Read the current tenant from the database connection ContextVar."""
        try:
            from framework.database.connection import get_current_tenant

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
            "message": redact_for_logging(record.getMessage()),
            "level": record.levelname,
            "logger": record.name,
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "ddsource": "python",
            "service": os.environ.get("DD_SERVICE", "agentflow"),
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
            entry["data"] = redact_for_logging(data)

        if record.exc_info:
            entry["error"] = {
                "kind": str(record.exc_info[0]),
                "message": redact_for_logging(str(record.exc_info[1])),
                "stack": redact_for_logging(
                    self.format(record) if self.formatter else logging.Formatter().formatException(record.exc_info)
                ),
            }

        return entry

    def _flush_loop(self) -> None:
        """Background thread that flushes batched logs to Datadog."""
        while not self._shutdown.is_set():
            self._shutdown.wait(timeout=self._flush_interval)
            self._flush()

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
        with contextlib.suppress(Exception):
            # Silently drop — we don't want logging failures to crash the app
            requests.post(
                self.INTAKE_URL,
                headers=headers,
                data=json.dumps(batch, default=json_serialize_default, ensure_ascii=False).encode("utf-8"),
                timeout=10,
            )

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

    def __init__(self, name: str = "enhanced_logger", level: int = logging.WARNING):
        self.logger = logging.getLogger(name)
        self.name = name
        self.min_level = level
        self.logger.setLevel(self.min_level)

        self.enabled_event_types: set[str] = set()
        self.enabled_agents: set[str] = set()
        self.enabled_tools: set[str] = set()

        self._startup_mode = True
        self._registered_tools = {}

        if not self.logger.handlers:
            has_json_formatter = any(isinstance(h.formatter, EnhancedJSONFormatter) for h in self.logger.handlers)
            if not has_json_formatter:
                formatter = EnhancedJSONFormatter()
                console_handler = logging.StreamHandler()
                console_handler.setFormatter(formatter)
                self.logger.addHandler(console_handler)
                self.logger.propagate = False
            else:
                pass

            # Add Datadog handler when API key is configured
            dd_api_key = os.environ.get("DATADOG_API_KEY")
            if dd_api_key:
                dd_handler = DatadogHandler(
                    api_key=dd_api_key,
                    env=os.environ.get("DD_ENV", os.environ.get("ENVIRONMENT", "dev")),
                )
                self.logger.addHandler(dd_handler)

    def set_verbosity(self, level: int | str):
        """Set the minimum log level for the logger."""
        numeric_level = logging._checkLevel(level.upper()) if isinstance(level, str) else level

        if not isinstance(numeric_level, int):
            # Use getLevelName for int -> str conversion
            logging.warning(
                f"Invalid log level provided: {level}. Keeping previous level: {logging.getLevelName(self.min_level)}"
            )
            return
        self.min_level = numeric_level
        self.logger.setLevel(self.min_level)
        # Use getLevelName for int -> str conversion
        logging.info(f"Logger '{self.name}' level set to {logging.getLevelName(self.min_level)}")

    def register_tool(self, tool_name: str, agent_name: str):
        """Register a tool for summary logging."""
        self._registered_tools[tool_name] = {"agent": agent_name}

    def disable_startup_mode(self):
        """Disable startup mode and log registration summary."""
        if not self._startup_mode:
            return

        self._startup_mode = False

        # Group tools by agent
        agent_tools = {}
        for tool_name, tool_info in self._registered_tools.items():
            agent_name = tool_info.get("agent", "unknown")
            if agent_name not in agent_tools:
                agent_tools[agent_name] = []
            agent_tools[agent_name].append(tool_name)

        # Log single summary
        summary = ["=== Registration Summary ==="]
        for agent_name in sorted(agent_tools.keys()):
            tools = agent_tools[agent_name]
            summary.append(f"{agent_name}: {len(tools)} tools")
        summary.append("=====================")

        self.info("\n".join(summary))

    def enable_event_types(self, event_types: list[str]):
        """Enable specific event types for logging."""
        self.enabled_event_types.update(event_types)

    def disable_event_types(self, event_types: list[str]):
        """Disable specific event types for logging."""
        self.enabled_event_types.difference_update(event_types)

    def enable_all_event_types(self):
        """Enable all event types for logging."""
        self.enabled_event_types = set()

    def enable_agents(self, agent_names: list[str]):
        """Enable logging for specific agents."""
        self.enabled_agents.update(agent_names)

    def disable_agents(self, agent_names: list[str]):
        """Disable logging for specific agents."""
        self.enabled_agents.difference_update(agent_names)

    def enable_tools(self, tool_names: list[str]):
        """Enable logging for specific tools."""
        self.enabled_tools.update(tool_names)

    def disable_tools(self, tool_names: list[str]):
        """Disable logging for specific tools."""
        self.enabled_tools.difference_update(tool_names)

    def should_log(self, level: str, event: str | None = None) -> bool:
        """Determine if a message should be logged based on startup mode and event type."""
        if not self._startup_mode:
            # When not in startup mode, only filter out debug logs
            return level != "DEBUG"

        # During startup, only log critical events
        if level in ("ERROR", "CRITICAL"):
            return True

        # Only allow specific startup messages
        allowed_messages = {
            "Success Agents server starting up",
            "Starting server on port",
            "Lifespan startup complete",
        }

        return any(msg in str(event) for msg in allowed_messages)

    def _log(
        self,
        level: int,
        msg: str,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        agent: str | None = None,
        tool: str | None = None,
        exc_info: Any | None = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        call_id: str | None = None,
        **kwargs,  # noqa: ARG002
    ):
        """Internal logging method with context and filtering."""
        if level < self.min_level:
            return

        if self.enabled_event_types and event not in self.enabled_event_types:
            return

        log_agent = agent or agent_var.get(None)
        if self.enabled_agents and log_agent not in self.enabled_agents:
            return

        log_tool = tool or tool_var.get(None)
        if self.enabled_tools and log_tool not in self.enabled_tools:
            return

        extra_context = {
            "event": event,
            "data": data,
            "agent": log_agent,
            "tool": log_tool,
            "conversation_id": conversation_id or conversation_id_var.get(None),
            "message_id": message_id or message_id_var.get(None),
            "call_id": call_id or call_id_var.get(None),
        }
        extra_context = {k: v for k, v in extra_context.items() if v is not None}

        self.logger.log(level, msg, exc_info=exc_info, extra=extra_context, stacklevel=2)

    def debug(
        self,
        msg: str,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        agent: str | None = None,
        tool: str | None = None,
        call_id: str | None = None,
        **kwargs,
    ):
        """Log a debug message."""
        self._log(logging.DEBUG, msg, event, data, agent, tool, call_id=call_id, **kwargs)

    def info(
        self,
        msg: str,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        agent: str | None = None,
        tool: str | None = None,
        call_id: str | None = None,
        **kwargs,
    ):
        """Log an info message."""
        self._log(logging.INFO, msg, event, data, agent, tool, call_id=call_id, **kwargs)

    def warning(
        self,
        msg: str,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        agent: str | None = None,
        tool: str | None = None,
        call_id: str | None = None,
        **kwargs,
    ):
        """Log a warning message."""
        self._log(logging.WARNING, msg, event, data, agent, tool, call_id=call_id, **kwargs)

    def error(
        self,
        msg: str,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        agent: str | None = None,
        tool: str | None = None,
        exc_info: Any = True,
        call_id: str | None = None,
        **kwargs,
    ):
        """Log an error message."""
        self._log(logging.ERROR, msg, event, data, agent, tool, exc_info, call_id=call_id, **kwargs)

    def critical(
        self,
        msg: str,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        agent: str | None = None,
        tool: str | None = None,
        exc_info: Any = True,
        call_id: str | None = None,
        **kwargs,
    ):
        """Log a critical message."""
        self._log(logging.CRITICAL, msg, event, data, agent, tool, exc_info, call_id=call_id, **kwargs)

    def exception(
        self,
        msg: str,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        agent: str | None = None,
        tool: str | None = None,
        call_id: str | None = None,
        **kwargs,
    ):
        """Log an exception message."""
        self._log(logging.ERROR, msg, event, data, agent, tool, exc_info=True, call_id=call_id, **kwargs)

    def log(
        self,
        level: int,
        msg: str,
        event: str | None = None,
        data: dict[str, Any] | None = None,
        agent: str | None = None,
        tool: str | None = None,
        exc_info: Any = None,
        call_id: str | None = None,
        **kwargs,
    ):
        """Log a message at the specified level."""
        self._log(level, msg, event, data, agent, tool, exc_info, call_id=call_id, **kwargs)

    def with_context(
        self,
        conversation_id: str | None = None,
        message_id: str | None = None,
        call_id: str | None = None,
        agent: str | None = None,
        tool: str | None = None,
    ):
        """
        Create a context manager for setting log context variables.
        Usage:
            with logger.with_context(conversation_id="abc", message_id="xyz", call_id="123"):
                logger.info("Processing request")
        """

        class ContextManager:
            def __init__(self, logger, conversation_id, message_id, call_id, agent, tool):
                self.logger = logger
                self.tokens = {}
                self.vars = {
                    "conversation_id": (conversation_id_var, conversation_id),
                    "message_id": (message_id_var, message_id),
                    "call_id": (call_id_var, call_id),
                    "agent": (agent_var, agent),
                    "tool": (tool_var, tool),
                }

            def __enter__(self):
                for name, (var, value) in self.vars.items():
                    if value is not None:
                        self.tokens[name] = var.set(value)
                return self.logger

            def __exit__(self, _exc_type, _exc_val, _exc_tb):
                for name, token in self.tokens.items():
                    var, _ = self.vars[name]
                    var.reset(token)
                self.tokens.clear()

        return ContextManager(self, conversation_id, message_id, call_id, agent, tool)


_enhanced_logger_singleton = None


def get_logger() -> EnhancedLogger:
    """Returns the singleton EnhancedLogger instance."""
    global _enhanced_logger_singleton
    if _enhanced_logger_singleton is None:
        _enhanced_logger_singleton = EnhancedLogger("agent_framework", level=logging.INFO)
        logging.info("EnhancedLogger singleton created.")
    return _enhanced_logger_singleton
