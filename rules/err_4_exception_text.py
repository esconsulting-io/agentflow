"""ERR-4: a caught exception's text does not reach clients or log messages.

- ERR-4/exception-text-response: exception text in an ``ApiError`` message, an ``HTTPException`` detail, a
  ``JSONResponse`` body or a hand-built ``{"type": "error"}`` frame. Under a ``details`` key, ``redact_text(...)`` /
  ``redact_value(...)`` is enough; a message must be authored.
- ERR-4/exception-text-log: exception text in a log call's message (its first argument), unless redacted.

Responses with a literal 4xx status are out of scope for the response rule: the exceptions caught there are
validation and domain errors whose message is written for the caller. Handlers that catch only
``DomainOperationError`` (and its subclasses), ``HTTPException`` or ``ApiError`` are not checked by either rule: that
text is already authored for the caller (ERR-3), so no waiver case is needed. The taint analysis is rules/_err4.py.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable, Iterator

from rules._err4 import log_leaks, response_leaks
from rules.engine.api import Rule, SourceFile, Visitor


def _once_per_line(leaks: Callable[[ast.Module], Iterable[tuple[int, str]]]) -> Callable[[SourceFile], Iterator]:
    """A sink inside nested handlers, or a frame inside a JSONResponse, is one finding."""

    def check(file: SourceFile) -> Iterator[tuple[int, str]]:
        seen: set[int] = set()
        for line, message in leaks(file.tree):
            if line not in seen:
                seen.add(line)
                yield line, message

    return check


RULES = [
    Rule(
        id="ERR-4/exception-text-response",
        title="caught exception text in an error response",
        mode="block",
        detector=Visitor(_once_per_line(response_leaks)),
        fixtures="err_4_exception_text_response",
        fix=(
            'Send an authored message: `ApiError(status, ErrorCode.X, "The upload could not be parsed.")`. Put '
            "diagnostic context in details through `redact_text(...)` / `redact_value(...)`, and log the exception "
            "server-side."
        ),
        example="agentflow_core/app/endpoints/tools.py:1005",
        rationale=(
            "Exception text (pydantic dumps, provider and driver errors, SQL) leaks internals, row values and "
            "secrets to clients, and is not a stable message they can show."
        ),
    ),
    Rule(
        id="ERR-4/exception-text-log",
        title="caught exception text interpolated into a log message",
        mode="block",
        detector=Visitor(_once_per_line(log_leaks)),
        fixtures="err_4_exception_text_log",
        fix=(
            'Log an authored message with `event=` and put the exception in `data=`: `data={"error_type": '
            'type(exc).__name__, "error": redact_text(str(exc), max_chars=500)}`, or pass `exc_info=True`. Or wrap '
            "the interpolation in `redact_text(...)`."
        ),
        example="agentflow_core/streaming/response.py:304",
        rationale=(
            "Raw exception text can carry row values, prompts and tokens into log storage, and a message that "
            "varies per failure cannot be grouped or alerted on."
        ),
    ),
]
