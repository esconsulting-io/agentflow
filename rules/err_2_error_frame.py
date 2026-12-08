"""ERR-2/error-frame: a hand-built ``{"type": "error"}`` stream frame."""

from __future__ import annotations

import ast

from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor


def check(file: SourceFile):
    for node in file.of(ast.Dict):
        if any(
            isinstance(key, ast.Constant)
            and key.value == "type"
            and isinstance(value, ast.Constant)
            and value.value == "error"
            for key, value in zip(node.keys, node.values, strict=True)
        ):
            yield node.lineno, '{"type": "error", ...}'


RULE = Rule(
    id="ERR-2/error-frame",
    title='hand-built {"type": "error"} stream frame',
    mode="ratchet",
    detector=Visitor(check),
    scope=PRODUCTION.but(exclude=["framework/streaming/event_json.py"]),
    fix=(
        "Build error frames with `create_error_event(...)` in framework/streaming/event_json.py so live, replayed and "
        "saved frames share one redacted, public shape."
    ),
    example="framework/streaming/event_json.py:230",
)
