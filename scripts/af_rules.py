"""Run AgentFlow's enforced code rules (``rules/``) against one shrink-only baseline.

Every gate is a rule file in ``rules/``. See ``docs/engineering/rules-engine.md`` (design) and
``docs/engineering/adding-a-rule.md`` (how to add one). ``make rules`` runs this; ``--help`` lists the options.
"""

from __future__ import annotations

import sys

from rules.engine.cli import main

if __name__ == "__main__":
    sys.exit(main())
