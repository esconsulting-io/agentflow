"""AgentFlow's enforced code rules: one file per rule, run by ``scripts/af_rules.py`` (``make rules``).

``rules/<slug>.py`` declares a rule; ``rules/fixtures/<slug>/`` holds its bad and good examples; ``rules/engine/`` is
the runner. ``docs/engineering/rules-engine.md`` explains the design, ``docs/engineering/adding-a-rule.md`` the steps.
This package is a development tool: it is not part of the distribution.
"""
