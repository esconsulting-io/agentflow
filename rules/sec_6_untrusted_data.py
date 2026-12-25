"""SEC-6: constrain untrusted data where it lands. Two machine-checkable parts of the rule.

- SEC-6/unbounded-pipe-read: a subprocess pipe read with no size bound (`proc.stdout.read()`, `.communicate()`).
- SEC-6/unsanitised-path-join: a caller-supplied file name joined into a filesystem path without a containment check.

Token hashing (the third part of SEC-6) is not reliably visible in the AST and stays a review check.
Rulebook: SEC-6. Fixtures: rules/fixtures/sec_6_unbounded_pipe_read/, rules/fixtures/sec_6_unsanitised_path_join/.
"""

from __future__ import annotations

import ast

from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_PIPES = frozenset({"stdout", "stderr"})
_FILENAME_HINTS = ("filename", "file_name")
_SANITISERS = frozenset({"resolve_path_under_root", "secure_filename", "basename", "sanitize_filename"})


def _attr_name(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return ""


def check_pipe_reads(file: SourceFile):
    for call in file.of(ast.Call):
        func = call.func
        if not isinstance(func, ast.Attribute):
            continue
        if func.attr == "read" and not call.args and not call.keywords and _attr_name(func.value) in _PIPES:
            yield call.lineno, f"{ast.unparse(func)}() reads the whole pipe"
        elif func.attr == "communicate" and _attr_name(func.value) not in {"", "self"}:
            yield call.lineno, f"{ast.unparse(func)}(...) buffers all output"


def _mentions_filename(node: ast.AST) -> bool:
    """True if the expression uses a file name the caller supplied, outside a sanitiser call."""
    if isinstance(node, ast.Call) and _attr_name(node.func) in _SANITISERS:
        return False
    if isinstance(node, ast.Attribute) and node.attr == "name":  # Path(x).name strips directories
        return False
    if isinstance(node, (ast.Name, ast.Attribute)):
        name = _attr_name(node).lower()
        if any(hint in name for hint in _FILENAME_HINTS):
            return True
    return any(_mentions_filename(child) for child in ast.iter_child_nodes(node))


def _is_path_join(node: ast.AST) -> list[ast.expr] | None:
    """The joined parts of ``os.path.join(...)`` / ``Path(...).joinpath(...)`` / ``a / b``, else None."""
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in {"join", "joinpath"}:
            owner = ast.unparse(func.value)
            if func.attr == "joinpath" or owner in {"os.path", "path", "posixpath"}:
                return list(node.args[1:] if func.attr == "join" else node.args)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return [node.right]
    return None


def check_path_joins(file: SourceFile):
    seen: set[int] = set()
    for node in file.nodes:
        parts = _is_path_join(node)
        if not parts or not isinstance(node, ast.expr):
            continue
        line = getattr(node, "lineno", 0)
        if line in seen:
            continue
        if any(_mentions_filename(part) for part in parts):
            seen.add(line)
            yield line, f"{ast.unparse(node)[:80]} joins a caller-supplied file name"


_FIX_PATH = (
    "Build the path inside the function that writes it with `resolve_path_under_root(root, ...)` "
    "(agentflow_core/knowledge/upload_staging.py), which resolves the path and rejects anything that escapes the root. "
    "Never rely on callers to have cleaned the name."
)

RULES = [
    Rule(
        id="SEC-6/unbounded-pipe-read",
        title="subprocess output read without a bound",
        mode="block",
        detector=Visitor(check_pipe_reads),
        scope=PRODUCTION,
        fixtures="sec_6_unbounded_pipe_read",
        fix=(
            "Read the pipe in bounded chunks (`await proc.stdout.read(MAX_BYTES)` or a loop that stops at a byte cap) "
            "and drain the other pipe concurrently so the child cannot block. Read `cap + 1` bytes so you can tell an "
            "over-size stream from one that fits, and fail or truncate when the cap is hit."
        ),
        example="agentflow_core/knowledge/parser_worker.py:374",
        rationale=(
            "A tool that prints without newlines, or a child that streams forever, fills an unbounded buffer and runs "
            "the replica out of memory."
        ),
    ),
    Rule(
        id="SEC-6/unsanitised-path-join",
        title="caller-supplied file name joined into a path",
        mode="block",
        detector=Visitor(check_path_joins),
        scope=PRODUCTION,
        fixtures="sec_6_unsanitised_path_join",
        fix=_FIX_PATH,
        example="agentflow_core/knowledge/upload_staging.py:100",
        waiver_cases={
            "code-owned-name": (
                "the file name is a literal or constant chosen in this repo, never a request, upload, tool argument or "
                "remote listing"
            ),
        },
        rationale=(
            "A file name such as `../../etc/cron.d/x` joined into a temp or storage path writes outside the intended "
            "directory. The check belongs where the path is built, not in every caller."
        ),
    ),
]
