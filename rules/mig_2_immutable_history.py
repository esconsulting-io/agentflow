"""MIG-2/immutable-history: merged migration history matches ``migrations/versions.lock``.

The check is ``tree_problems`` in ``scripts/check_migration_lock.py``. The script keeps ``--update`` (record new
revisions and helpers) and ``--base-lock`` (the ``migration-lock`` workflow's PR gate against main's lock).
"""

from __future__ import annotations

from collections.abc import Iterator

from rules.engine.api import Finding, Rule, Scope, Script
from rules.engine.repo import Repo
from scripts import check_migration_lock as lock

_ID = lock.RULE
LOCK = "migrations/versions.lock"


def run(repo: Repo) -> Iterator[Finding]:
    for problem in lock.tree_problems(repo.root / "migrations"):
        name, _, message = problem.partition(": ")
        path = name if (repo.root / name).is_file() else LOCK
        yield Finding(_ID, path, 0, message, key=name)


RULE = Rule(
    id=_ID,
    title="merged migration history differs from migrations/versions.lock",
    detector=Script(run),
    mode="block",
    waivers="none",
    scope=Scope(include=("migrations/**",), suffixes=()),
    fix=lock.FIX,
    example="migrations/README.md",
    rationale=(
        "Tenants that already ran a revision never see an edit to it, while new or lagging tenants run the edited "
        "code, so an edit to merged history makes tenant schemas diverge. Merged history is append-only."
    ),
)
