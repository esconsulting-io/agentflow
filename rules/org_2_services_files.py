"""ORG-2/services-files: framework/services is closed to new modules; its file count only shrinks."""

from __future__ import annotations

from rules.engine.api import Finding, Rule, Scope, Script

RULE_ID = "ORG-2/services-files"
SERVICES = Scope(include=("framework/services/**",), exclude=("**/__pycache__/**",))
# One counter for the whole package, recorded on its __init__ so a new module anywhere under it raises the count.
COUNT_KEY = "framework/services/__init__.py"


def run(repo):
    for path in repo.files(SERVICES):
        yield Finding(RULE_ID, path, 1, f"{path} is a services module", key=COUNT_KEY)


RULE = Rule(
    id=RULE_ID,
    title="new module under framework/services",
    detector=Script(run),
    mode="ratchet",
    waivers="none",
    scope=SERVICES,
    fix=(
        "Put new code in the domain package it belongs to (framework/execution, framework/evals, ...) rather than "
        "framework/services; moving a module out lowers the count."
    ),
    example="framework/job_control/job_metadata.py:1",
)
