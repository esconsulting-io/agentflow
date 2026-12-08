"""SEC-6/sandbox-stdio: sandbox worker output is read only through the bounded frame channel."""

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
            yield node.lineno, "subprocess.Popen(...) starts a worker outside spawn_channel_worker"
        elif owner == "os" and name == "read":
            yield node.lineno, "os.read(...) on a worker pipe"
        elif name in _READS or name == "read" and isinstance(func, ast.Attribute) and call_name(func.value) in _STDIO:
            yield node.lineno, f"{ast.unparse(func)}(...) reads worker output without a bound"
    for node in file.of(ast.Import, ast.ImportFrom):
        modules = [alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module or ""]
        if "selectors" in modules:
            yield node.lineno, "selectors: worker pipes are multiplexed only by the frame channel"


RULE = Rule(
    id="SEC-6/sandbox-stdio",
    title="sandbox worker output read outside the frame channel",
    detector=Visitor(check),
    scope=Scope(
        include=("framework/tools/sandbox/**", "tools/data/**"),
        exclude=("framework/tools/sandbox/channel.py", "framework/tools/sandbox/worker_launcher.py"),
    ),
    mode="block",
    fix=(
        "Start sandbox workers with framework.tools.sandbox.channel.spawn_channel_worker and talk to them through "
        "its SandboxChannel: frames arrive on a pipe user code cannot write, each frame is capped "
        "(SandboxWorkerOutputLimitError), and stdout/stderr are drained into a bounded diagnostic tail."
    ),
    example="framework/tools/sandbox/channel.py",
    rationale=(
        "A worker runs untrusted code. Reading its stdout as the RPC channel lets console output break or forge "
        "calls, an unbounded read lets one tool exhaust host memory, and an undrained pipe blocks a valid result. "
        "tests/component/tools/test_sandbox_channel_contract.py pins the channel's behaviour per runtime."
    ),
)
