"""TEST-3/slow-sleep: unit and component tests that sleep over 50 ms or assert on elapsed time are slow and flaky."""

from __future__ import annotations

import ast
import re

from rules._ast import call_name, receiver
from rules.engine.api import Rule, Scope, SourceFile, Visitor

MAX_TEST_SLEEP_SECONDS = 0.05
# A clock read: the only way a test can measure elapsed time. A payload field named ``duration`` is data, not a clock.
_CLOCK_READ = re.compile(r"(?:perf_counter|perf_counter_ns|monotonic|monotonic_ns|time|time_ns)\(\)$")
FAST_TESTS = Scope(include=("tests/unit/**", "tests/component/**"), exclude=("**/__pycache__/**",))


def _numeric(value: ast.expr) -> float | None:
    if isinstance(value, ast.Constant) and isinstance(value.value, (int, float)) and not isinstance(value.value, bool):
        return float(value.value)
    return None


def _module_constants(tree: ast.Module) -> dict[str, float]:
    constants: dict[str, float] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and (number := _numeric(node.value)) is not None
        ):
            constants[node.targets[0].id] = number
    return constants


def _is_slow_sleep(call: ast.Call, constants: dict[str, float]) -> bool:
    if call_name(call.func) != "sleep" or receiver(call.func) not in {"asyncio", "time"} or not call.args:
        return False
    value = call.args[0]
    seconds = constants.get(value.id) if isinstance(value, ast.Name) else _numeric(value)
    return seconds is not None and seconds > MAX_TEST_SLEEP_SECONDS


def _is_clock_value(value: ast.expr, names: set[str]) -> bool:
    """A clock reading, or arithmetic over clock readings, clock names and numbers (``now() - start``)."""
    if isinstance(value, ast.Call):
        return bool(_CLOCK_READ.match(ast.unparse(value).split(".")[-1]))
    if isinstance(value, ast.Name):
        return value.id in names
    if isinstance(value, ast.BinOp):
        operands = (value.left, value.right)
        return all(_is_clock_value(o, names) or _numeric(o) is not None for o in operands) and any(
            _is_clock_value(o, names) for o in operands
        )
    if isinstance(value, ast.UnaryOp):
        return _is_clock_value(value.operand, names)
    return False


def _clock_names(function: ast.AST) -> set[str]:
    """Local names holding a clock reading or arithmetic over one (``start``, ``elapsed = now() - start``)."""
    names: set[str] = set()
    changed = True
    while changed:
        changed = False
        for node in ast.walk(function):
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                target, value = node.targets[0].id, node.value
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                target, value = node.target.id, node.value
            else:
                continue
            if target not in names and _is_clock_value(value, names):
                names.add(target)
                changed = True
    return names


def _is_elapsed(value: ast.expr, clock_names: set[str], elapsed_names: set[str]) -> bool:
    """A duration measured on the wall clock: a difference of clock values, or a name holding one."""
    if isinstance(value, ast.Name):
        return value.id in elapsed_names
    return (
        isinstance(value, ast.BinOp)
        and isinstance(value.op, ast.Sub)
        and _is_clock_value(value.left, clock_names)
        and _is_clock_value(value.right, clock_names)
    )


def _elapsed_names(function: ast.AST, clock_names: set[str]) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and _is_elapsed(node.value, clock_names, names)
        ):
            names.add(node.targets[0].id)
    return names


def _measures_time(test: ast.expr, clock_names: set[str], elapsed_names: set[str]) -> bool:
    """An assert that compares an elapsed wall-clock duration against something."""
    return any(
        _is_elapsed(child, clock_names, elapsed_names)
        for compare in ast.walk(test)
        if isinstance(compare, ast.Compare)
        for operand in (compare.left, *compare.comparators)
        for child in ast.walk(operand)
        if isinstance(child, ast.expr)
    )


def check(file: SourceFile):
    constants = _module_constants(file.tree)
    for node in file.of(ast.Call):
        if _is_slow_sleep(node, constants):
            yield node.lineno, ast.unparse(node)
    seen: set[int] = set()
    for function in file.of(ast.FunctionDef, ast.AsyncFunctionDef):
        clock_names = _clock_names(function)
        elapsed_names = _elapsed_names(function, clock_names)
        for node in ast.walk(function):
            if (
                isinstance(node, ast.Assert)
                and id(node) not in seen
                and _measures_time(node.test, clock_names, elapsed_names)
            ):
                seen.add(id(node))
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
