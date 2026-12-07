"""Run AgentFlow's enforced code rules (``rules/``) against one shrink-only baseline.

Every gate is a rule file in ``rules/``. See ``docs/engineering/rules-engine.md`` (design) and
``docs/engineering/adding-a-rule.md`` (how to add one). ``make rules`` runs this; ``--help`` lists the options.
"""

from __future__ import annotations

from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from rules.engine.cli import main  # noqa: E402 - the repo root must be importable first

if __name__ == "__main__":
    sys.exit(main())
