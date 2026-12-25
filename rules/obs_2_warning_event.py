"""OBS-2/warning-event: warning-or-above log calls carry a stable ``event=`` name."""

from __future__ import annotations

import ast

from rules._ast import EVENT_LEVELS, is_log_call
from rules.engine.api import Rule, SourceFile, Visitor


def check(file: SourceFile):
    for node in file.of(ast.Call):
        if is_log_call(node.func, EVENT_LEVELS) and not any(keyword.arg == "event" for keyword in node.keywords):
            yield node.lineno, f"{ast.unparse(node.func)}(...)"


RULE = Rule(
    id="OBS-2/warning-event",
    title="warning-or-above log call without event=",
    mode="block",
    detector=Visitor(check),
    fix=(
        'Give the call a stable dotted event name and put identifiers in data=: `logger.warning("Tenant poll timed '
        'out", event="scheduler.poll.timeout", data={"tenant": name})`.'
    ),
    example="agentflow_core/app/endpoints/llm.py:400",
)
