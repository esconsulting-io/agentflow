"""SEC-6/sandbox-stdio: sandbox workers are started and read only through SugarBun's bounded worker protocol."""

from __future__ import annotations

import ast

from rules._ast import call_name, receiver
from rules.engine.api import Rule, Scope, SourceFile, Visitor

# Reading a worker's pipes by hand is how unbounded buffers and protocol-on-stdout came about (CQ-066).
_READS = frozenset({"readline", "readlines", "communicate"})
_STDIO = frozenset({"stdout", "stderr"})


def check(file: SourceFile):
    for node in file.of(ast.Call):
        func = node.func
        name = call_name(func)
        owner = receiver(func)
        if owner == "subprocess" and name == "Popen":
            yield node.lineno, "subprocess.Popen(...) starts a worker outside SugarBun"
        elif owner == "os" and name == "read":
            yield node.lineno, "os.read(...) on a worker pipe"
        elif name in _READS or name == "read" and isinstance(func, ast.Attribute) and call_name(func.value) in _STDIO:
            yield node.lineno, f"{ast.unparse(func)}(...) reads worker output without a bound"
    for node in file.of(ast.Import, ast.ImportFrom):
        modules = [alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module or ""]
        if "selectors" in modules:
            yield node.lineno, "selectors: worker pipes are multiplexed only by SugarBun"


RULE = Rule(
    id="SEC-6/sandbox-stdio",
    title="sandbox worker output read outside SugarBun",
    detector=Visitor(check),
    scope=Scope(
        include=("agentflow_core/tools/sandbox/**", "agentflow_core/bundled/tools/data/**"),
    ),
    mode="block",
    fix=(
        "Start sandbox workers with the sugarbun binding (agentflow_core.tools.sandbox.sugarbun_pool for tools, "
        "agentflow_core.tools.sandbox.worker_pool for Pyodide): SugarBun's supervisor owns "
        "the worker's pipes, caps the "
        "result (max_stdout_bytes) and the captured console output (max_stderr_bytes), and kills the worker at its "
        "limits."
    ),
    example="agentflow_core/tools/sandbox/sugarbun_pool.py",
    rationale=(
        "A worker runs untrusted code. Reading its stdout as the RPC channel lets console output break or forge "
        "calls, an unbounded read lets one tool exhaust host memory, and an undrained pipe blocks a valid result. "
        "tests/component/tools/test_sandbox_channel_contract.py pins the behaviour on SugarBun."
    ),
)
