"""TEST-3/slow-sleep: unit and component tests that sleep over 50 ms or assert on elapsed time are slow and flaky."""

from __future__ import annotations

import ast
import re

from rules._ast import call_name, receiver
from rules.engine.api import Rule, Scope, SourceFile, Visitor

MAX_TEST_SLEEP_SECONDS = 0.05
_CLOCK_OR_ELAPSED = re.compile(r"elapsed|duration|\btook\b|perf_counter\(|monotonic\(|time\.time\(")
FAST_TESTS = Scope(include=("tests/unit/**", "tests/component/**"), exclude=("**/__pycache__/**",))


def _is_slow_sleep(call: ast.Call) -> bool:
    if call_name(call.func) != "sleep" or receiver(call.func) not in {"asyncio", "time"} or not call.args:
        return False
    value = call.args[0]
    return (
        isinstance(value, ast.Constant)
        and isinstance(value.value, (int, float))
        and not isinstance(value.value, bool)
        and value.value > MAX_TEST_SLEEP_SECONDS
    )


def check(file: SourceFile):
    for node in file.of(ast.Call):
        if _is_slow_sleep(node):
            yield node.lineno, ast.unparse(node)
    for node in file.of(ast.Assert):
        if _CLOCK_OR_ELAPSED.search(ast.unparse(node.test)):
            yield node.lineno, "asserts on elapsed time"


RULE = Rule(
    id="TEST-3/slow-sleep",
    title=f"unit/component test sleeps over {int(MAX_TEST_SLEEP_SECONDS * 1000)} ms or asserts on elapsed time",
    detector=Visitor(check),
    mode="ratchet",
    scope=FAST_TESTS,
    fix=(
        "Wait on the event itself (an asyncio.Event, the awaited task, a polled condition with a deadline) and drive "
        "time with a fake clock instead of sleeping or asserting on wall-clock durations."
    ),
    example="tests/conftest.py:1",
)
