"""CFG-1/settings-module-import: ``from config import settings`` imports the module, not the validated object."""

from __future__ import annotations

import ast

from rules.engine.api import Rule, SourceFile, Visitor


def check(file: SourceFile):
    for node in file.of(ast.ImportFrom):
        if (
            node.module in {"config", "agentflow_core.config"}
            and node.level == 0
            and any(alias.name == "settings" for alias in node.names)
        ):
            yield node.lineno, "from config import settings"


RULE = Rule(
    id="CFG-1/settings-module-import",
    title="`from config import settings` imports the settings module",
    mode="block",
    detector=Visitor(check),
    fix=(
        "Import the validated object: `from agentflow_core.config.settings import settings`, "
        "then read `settings.NAME`. The module "
        "also holds import-time constants that bypass validation and test overrides. "
        "`from config import environment as envvars` stays the accessor for EnvVar reads."
    ),
    example="agentflow_core/cancellation.py:29",
)
