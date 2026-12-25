"""ERR-4 taint analysis shared by the exception-text rules. Not a rule (the leading underscore keeps the loader out).

Inside ``except E as name:``, a value carries the caught exception's text when it is the bare name, ``str(name)`` /
``repr(name)`` (or any expression over them: f-strings, ``+``, ``.format``), one of the text attributes below
(``name.args``, ``name.response.text`` ...) or ``name.errors()`` / ``name.json()``. A handler-local name assigned from
such a value carries it too (``message = f"... {exc}"; raise ApiError(..., message)``), in statement order.

``type(name).__name__``, ``name.status_code`` and other non-text attributes are not exception text. ``redact_text``
/ ``redact_value`` make a value safe where the rule says redaction is enough (details, log messages), never in an
error message, which must be authored.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import dataclass, field
import re

from rules._ast import call_name, receiver

TEXT_ATTRS = frozenset({"args", "detail", "message", "msg", "text", "body", "response", "stderr", "stdout"})
TEXT_METHODS = frozenset({"errors", "json"})
REDACTORS = frozenset({"redact_text", "redact_value"})
LOG_METHODS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "critical"})
# Calls over the exception that yield no text from it.
_OPAQUE_CALLS = frozenset({"type", "isinstance", "issubclass", "id", "len", "bool", "hasattr", "callable"})
# Calls that turn their arguments into text, and words that mark a helper doing the same.
_TEXT_CALLS = frozenset({"str", "repr", "ascii", "format", "join", "dumps", "getattr", "format_exception", "dict"})
_TEXT_WORDS = frozenset(
    {"message", "msg", "text", "detail", "details", "error", "reason", "str", "format", "describe", "summary"}
    | {"summarize", "explain", "diagnostic", "redact", "repr"}
)
# A DomainOperationError's message is authored for the caller (ERR-3,
# agentflow_core/domain_errors.py), so a handler that
# catches only those does not leak. Subclasses defined in another module are listed here; tests/unit/rules keeps the
# list in step with the tree. Subclasses defined in the checked file are found by name. An HTTPException or ApiError
# already is a client response: passing its detail on adds no new text.
DOMAIN_ERRORS = frozenset({"DomainOperationError", "ConversationAccessDenied", "PrivateToolAssignmentError"})
AUTHORED_EXCEPTIONS = DOMAIN_ERRORS | {"HTTPException", "ApiError"}


def _builds_text(name: str) -> bool:
    """Whether a call fed the exception returns its text: ``str``, ``"; ".join``, ``_tool_error_message(exc)``.

    A helper that reads structured fields off the exception (``sqlstate(exc)``, ``constraint_name(exc)``,
    ``classify(exc)``) does not; its name tells them apart.
    """
    words = {word.lower() for word in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])", name)}
    return name in _TEXT_CALLS or not words.isdisjoint(_TEXT_WORDS)


def _redactor(name: str) -> bool:
    """``redact_text``, ``redact_value`` and local wrappers such as ``_redact_provider_diagnostic``."""
    return name in REDACTORS or name.lstrip("_").startswith("redact")


def _root_name(node: ast.expr) -> str | None:
    """``exc.response.text`` -> ``exc``; anything that is not a plain attribute chain -> None."""
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


@dataclass
class Taint:
    """The caught name plus handler-locals assigned from its text: ``True`` raw, ``False`` only under a redactor."""

    caught: str
    locals: dict[str, bool] = field(default_factory=dict)

    def carries(self, node: ast.AST | None, *, redacted_ok: bool) -> bool:
        """Whether ``node`` carries the exception's text; with ``redacted_ok`` a redactor call clears it."""
        if node is None:
            return False
        if isinstance(node, ast.Name):
            if node.id == self.caught:
                return True
            raw = self.locals.get(node.id)
            return raw is not None and (raw or not redacted_ok)
        if isinstance(node, ast.Attribute):
            if _root_name(node) == self.caught:
                # The last attribute decides: ``exc.response.text`` is text, ``exc.response.status_code`` is not.
                return node.attr in TEXT_ATTRS
            return self.carries(node.value, redacted_ok=redacted_ok)
        if isinstance(node, ast.Call):
            return self._call_carries(node, redacted_ok=redacted_ok)
        return any(self.carries(child, redacted_ok=redacted_ok) for child in ast.iter_child_nodes(node))

    def _call_carries(self, node: ast.Call, *, redacted_ok: bool) -> bool:
        func = node.func
        name = call_name(func)
        if redacted_ok and _redactor(name):
            return False
        if isinstance(func, ast.Name) and name in _OPAQUE_CALLS:
            return False
        if isinstance(func, ast.Name) and name == "getattr" and len(node.args) >= 2:
            attribute = node.args[1]
            if self.carries(node.args[0], redacted_ok=redacted_ok) and isinstance(attribute, ast.Constant):
                return attribute.value in TEXT_ATTRS
        if isinstance(func, ast.Attribute):
            if _root_name(func) == self.caught and func.attr in TEXT_METHODS:
                return True
            # ``str(exc).lower()``, ``exc.message.strip()``: a method on text is text.
            on_caught = isinstance(func.value, ast.Name) and func.value.id == self.caught
            if not on_caught and self.carries(func.value, redacted_ok=redacted_ok):
                return True
        if not _builds_text(name):
            return False
        return any(self.carries(arg, redacted_ok=redacted_ok) for arg in node.args) or any(
            self.carries(keyword.value, redacted_ok=redacted_ok) for keyword in node.keywords
        )

    def payload(self, node: ast.AST | None) -> bool:
        """A client-bound payload: raw text anywhere, except under a ``details`` key where redaction is enough."""
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                is_details = isinstance(key, ast.Constant) and key.value == "details"
                if self.carries(value, redacted_ok=True) if is_details else self.payload(value):
                    return True
                if key is not None and self.carries(key, redacted_ok=False):
                    return True
            return False
        return self.carries(node, redacted_ok=False)


def _local_subclasses(tree: ast.Module) -> set[str]:
    """Classes in this file that subclass an authored exception, transitively."""
    known = set(AUTHORED_EXCEPTIONS)
    classes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
    changed = True
    while changed:
        changed = False
        for node in classes:
            if node.name not in known and any(call_name(base) in known for base in node.bases):
                known.add(node.name)
                changed = True
    return known


def _handler_nodes(handler: ast.ExceptHandler) -> list[ast.AST]:
    return [node for statement in handler.body for node in ast.walk(statement)]


def tainted_handlers(tree: ast.Module) -> Iterator[tuple[Taint, list[ast.AST]]]:
    """Every named ``except`` handler that can leak, with its taint and body nodes (in source order)."""
    authored = _local_subclasses(tree)
    for handler in (node for node in ast.walk(tree) if isinstance(node, ast.ExceptHandler)):
        if handler.name is None or handler.type is None:
            continue
        caught_types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
        if all(call_name(node) in authored for node in caught_types):
            continue
        nodes = _handler_nodes(handler)
        taint = Taint(handler.name)
        assignments = sorted(
            (node for node in nodes if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign))),
            key=lambda node: (node.lineno, node.col_offset),
        )
        for node in assignments:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [target.id for target in targets if isinstance(target, ast.Name)]
            if not names or node.value is None or not taint.carries(node.value, redacted_ok=False):
                continue
            raw = taint.carries(node.value, redacted_ok=True)
            for name in names:
                taint.locals[name] = raw or taint.locals.get(name, False)
        yield taint, nodes


def _argument(call: ast.Call, index: int, keyword: str) -> ast.expr | None:
    if len(call.args) > index:
        return call.args[index]
    return next((item.value for item in call.keywords if item.arg == keyword), None)


def _is_error_frame(node: ast.Dict) -> bool:
    """A hand-built ``{"type": "error", ...}`` stream frame."""
    return any(
        isinstance(key, ast.Constant)
        and key.value == "type"
        and isinstance(value, ast.Constant)
        and value.value == "error"
        for key, value in zip(node.keys, node.values, strict=True)
    )


def _client_error(call: ast.Call, index: int) -> bool:
    """A status that is provably 4xx: ``400``, ``status.HTTP_404_NOT_FOUND``. Variables and 5xx are not."""
    status = _argument(call, index, "status_code")
    if isinstance(status, ast.Constant) and isinstance(status.value, int):
        return 400 <= status.value < 500
    return isinstance(status, ast.Attribute) and status.attr.startswith("HTTP_4")


def response_leaks(tree: ast.Module) -> Iterator[tuple[int, str]]:
    """Exception text in an ``ApiError`` message, ``HTTPException`` detail, ``JSONResponse`` content or error frame.

    Responses with a literal 4xx status are out of scope: their caught exceptions are overwhelmingly validation and
    domain errors whose message is written for the caller. A 5xx, a status the AST cannot pin down, and a stream error
    frame report a failure the client cannot fix, so the text there is internal.
    """
    for taint, nodes in tainted_handlers(tree):
        for node in nodes:
            if isinstance(node, ast.Dict) and _is_error_frame(node) and taint.payload(node):
                yield node.lineno, f'{{"type": "error"}} frame carries {taint.caught} text'
            if not isinstance(node, ast.Call):
                continue
            name = call_name(node.func)
            if _client_error(node, 1 if name == "JSONResponse" else 0):
                continue
            if name == "ApiError":
                message, details = _argument(node, 2, "message"), _argument(node, 3, "details")
                if taint.carries(message, redacted_ok=False):
                    yield node.lineno, f"ApiError message carries {taint.caught} text"
                elif taint.carries(details, redacted_ok=True):
                    yield node.lineno, f"ApiError details carry unredacted {taint.caught} text"
            elif name == "HTTPException" and taint.payload(_argument(node, 1, "detail")):
                yield node.lineno, f"HTTPException detail carries {taint.caught} text"
            elif name == "JSONResponse" and taint.payload(_argument(node, 0, "content")):
                yield node.lineno, f"JSONResponse content carries {taint.caught} text"


def log_leaks(tree: ast.Module) -> Iterator[tuple[int, str]]:
    """Exception text in the message (first argument) of a log call on a receiver named like a logger."""
    for taint, nodes in tainted_handlers(tree):
        for node in nodes:
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in LOG_METHODS
                and "log" in receiver(node.func).lower()
                and node.args
                and taint.carries(node.args[0], redacted_ok=True)
            ):
                yield node.lineno, f"{receiver(node.func)}.{node.func.attr} message carries {taint.caught} text"
