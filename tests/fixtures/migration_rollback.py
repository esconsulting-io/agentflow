"""The newest tenant revision a real upgrade-then-downgrade rehearsal can return from.

``0300_agent_lab_candidate_response_contract`` refuses to downgrade (the old duplicated Agent Lab metadata cannot be
reconstructed), so a rehearsal that walks the chain back below it upgrades to that revision's parent, not to head.
"""

from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from agentflow_core._migration_imports import migration_imports

_ROOT = Path(__file__).resolve().parents[2]
_IRREVERSIBLE_REVISION = "0300_agent_lab_candidate_response_contract"


@migration_imports()
def _parent_of_irreversible_revision() -> str:
    config = Config(str(_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(_ROOT / "agentflow_core" / "migrations"))
    revision = ScriptDirectory.from_config(config).get_revision(_IRREVERSIBLE_REVISION)
    if revision is None or not isinstance(revision.down_revision, str):
        raise RuntimeError(f"{_IRREVERSIBLE_REVISION} must have exactly one parent revision")
    return revision.down_revision


REVERSIBLE_HEAD = _parent_of_irreversible_revision()
