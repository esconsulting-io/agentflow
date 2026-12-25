"""CFG-3/master-key-read: ``ENCRYPTION_KEY`` read anywhere but agentflow_core/config/master_key.py."""

from __future__ import annotations

import ast

from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_NAME = "ENCRYPTION_KEY"


def check(file: SourceFile):
    for node in file.of(ast.Attribute):
        if node.attr == _NAME and isinstance(node.ctx, ast.Load):
            yield node.lineno, f"<...>.{_NAME}"
    for node in file.of(ast.Call):
        if any(isinstance(arg, ast.Constant) and arg.value == _NAME for arg in node.args):
            yield node.lineno, f"call with {_NAME!r}"
    for node in file.of(ast.Subscript):
        if isinstance(node.slice, ast.Constant) and node.slice.value == _NAME:
            yield node.lineno, f"[{_NAME!r}]"


RULE = Rule(
    id="CFG-3/master-key-read",
    title="ENCRYPTION_KEY read outside agentflow_core/config/master_key.py",
    detector=Visitor(check),
    waivers="none",
    scope=PRODUCTION.but(exclude=["agentflow_core/config/master_key.py", "agentflow_core/config/settings.py"]),
    fix=(
        "Call `config.master_key.master_key_bytes()`: it reads ENCRYPTION_KEY at call time, validates it (64 hex "
        "characters) and returns the 32-byte key. Derive purpose keys from those bytes; never read or re-parse the "
        "variable yourself."
    ),
    example="agentflow_core/utils/encryption.py:28",
    rationale=(
        "Each reader re-implemented the hex and length checks with its own error, and one signed OAuth state with "
        "the unvalidated string. One reader keeps the key's format and its error messages in one place."
    ),
)
