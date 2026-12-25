"""ORG-2/services-files: keep Python modules out of agentflow_core/services."""

from __future__ import annotations

from rules.engine.api import Finding, Rule, Scope, Script

RULE_ID = "ORG-2/services-files"
SERVICES = Scope(include=("agentflow_core/services/**",), exclude=("**/__pycache__/**",))
# Group findings under the same key for any depth in the former package.
COUNT_KEY = "agentflow_core/services/__init__.py"


def run(repo):
    for path in repo.files(SERVICES):
        yield Finding(RULE_ID, path, 1, f"{path} is a services module", key=COUNT_KEY)


RULE = Rule(
    id=RULE_ID,
    title="new module under agentflow_core/services",
    detector=Script(run),
    mode="block",
    waivers="none",
    scope=SERVICES,
    fix="Put the module in its domain package, such as agentflow_core/execution, "
    "agentflow_core/evals or agentflow_core/goals.",
    example="agentflow_core/job_control/job_metadata.py:1",
)
