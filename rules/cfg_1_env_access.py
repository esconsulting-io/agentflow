"""CFG-1/env-access: process environment read outside config/."""

from __future__ import annotations

import ast

from rules.engine.api import PRODUCTION, Rule, SourceFile, Visitor

_ENV_NAMES = frozenset({"environ", "getenv", "environb", "getenvb", "putenv", "unsetenv"})


def check(file: SourceFile):
    imported = {
        alias.asname or alias.name
        for node in file.of(ast.ImportFrom)
        if node.module == "os"
        for alias in node.names
        if alias.name in _ENV_NAMES
    }
    for node in file.of(ast.Attribute):
        if node.attr in _ENV_NAMES and isinstance(node.value, ast.Name) and node.value.id == "os":
            yield node.lineno, f"os.{node.attr}"
    for node in file.of(ast.Name):
        if node.id in imported and isinstance(node.ctx, ast.Load):
            yield node.lineno, f"{node.id} (from os)"


RULE = Rule(
    id="CFG-1/env-access",
    title="process environment read outside config/",
    mode="block",
    detector=Visitor(check),
    scope=PRODUCTION.but(exclude=["config/**", "framework/tenant_discovery.py"]),
    fix=(
        "Read the environment only through config/: a typed `settings` field for startup configuration, or an "
        "`EnvVar` declared with a description in config/environment.py (`envvars.NAME.get()`, read at call time). "
        "Data-chosen names use `envvars.read_env(name)`; whole-environment forwarding uses "
        "`envvars.process_environment()`. Tenant scope goes through framework.tenant_discovery.resolve_tenants()."
    ),
    example="config/environment.py:25",
)
