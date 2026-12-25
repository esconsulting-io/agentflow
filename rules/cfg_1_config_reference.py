"""CFG-1/config-reference: docs/configuration-reference.md is generated from config/ and is current.

The check is ``is_current`` in ``scripts/gen_settings_docs.py``; running the script without ``--check`` regenerates
the reference.
"""

from __future__ import annotations

from collections.abc import Iterator

from rules.engine.api import Finding, Rule, Scope, Script
from rules.engine.repo import Repo
from scripts import gen_settings_docs as reference

_ID = "CFG-1/config-reference"
OUTPUT = "docs/configuration-reference.md"


def run(repo: Repo) -> Iterator[Finding]:
    if not reference.is_current(repo.root / OUTPUT):
        yield Finding(_ID, OUTPUT, 0, "out of date with config/", key=OUTPUT)


RULE = Rule(
    id=_ID,
    title="configuration reference is out of date",
    detector=Script(run),
    mode="block",
    waivers="none",
    scope=Scope(include=("agentflow_core/config/**", OUTPUT), suffixes=(".py", ".md")),
    fix=reference.STALE_FIX,
    example=OUTPUT,
    rationale=(
        "Operators configure deployments from the reference. Generating it from the code that reads each variable "
        "keeps names, types and defaults true; a hand-edited or stale reference documents settings that do not exist."
    ),
)
