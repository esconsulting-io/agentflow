"""NEUT-1/customer-names: Core never names a hosted customer (rulebook NEUT-1, roadmap A7).

Not in runtime code, wire keys, defaults, migration machinery, tests or CI. Customer-specific code belongs in that
customer's AgentFlowExtension.

The denylist is ``verification/customer_name_denylist.txt``: one SHA-256 of a lowercase name per line (``<sha256>
<length>``), so the open-source tree does not itself disclose who the customers are. A name matches at the start of
any letter run, case ignored: for a customer "acme" it catches ``ACME_TOKEN``, ``acme_persisted`` and ``AcmeUS``, but
not a name inside a longer word. Immutable migration revisions (``migrations/versions/``) are exempt.

Existing hits are ratcheted per file in verification/rules_baseline.json; each baselined file has its reviewed
reason in ``REASONS`` below. Add a name to the denylist with ``python scripts/check_customer_names.py --hash NAME``.
"""

from __future__ import annotations

from collections.abc import Iterator
import hashlib
from pathlib import Path
import re

from rules.engine.api import Finding, Rule, Scope, Script
from rules.engine.repo import Repo

_ID = "NEUT-1/customer-names"
DENYLIST = "verification/customer_name_denylist.txt"
# Rulebook NEUT-1 scope, plus the top-level entrypoint, examples and package metadata; any file type.
SCOPE = (
    ".env.sample",
    ".github",
    "agents",
    "app",
    "config",
    "connection_providers",
    "content_packs",
    "examples",
    "framework",
    "main.py",
    "migrations",
    "prompts",
    "pyproject.toml",
    "scripts",
    "tests",
    "tools",
)
EXEMPT_PREFIXES = ("migrations/versions/",)  # Hash-locked history: bytes never change.
_WORD = re.compile(r"[A-Za-z]+")

_RELEASE = (
    "Release machinery: stable promotion reads the reference deployment's soak evidence. Neutralise with a "
    "configurable reference deployment (out of scope for the code-quality campaign: release files are frozen)."
)
# Why each baselined file still names a customer. Reviewed by a Core owner; a file leaves when its count reaches 0.
REASONS: dict[str, str] = {
    ".github/workflows/auto-promote.yml": _RELEASE,
    ".github/workflows/release-cut.yml": _RELEASE,
    "framework/evals/demo_simulation.py": (
        "Wire key of the legacy_demo_v1 eval simulation. Not fixable in Core alone: the customer's extension artifact "
        "model validates this exact field on the simulation's output, so renaming it breaks those evals. Fix: move "
        "the simulation into that extension and default interaction_mode to generic_v1 (cross-repo follow-up)."
    ),
    "scripts/release/auto_promote.py": _RELEASE,
    "scripts/release/evidence.py": _RELEASE,
    "tests/release/test_auto_promote.py": "Fixture for the release machinery above; moves with it.",
    "tests/release/test_evidence.py": "Fixture for the release machinery above; moves with it.",
}


def name_hash(name: str) -> str:
    return hashlib.sha256(name.strip().lower().encode()).hexdigest()


def load_denylist(path: Path) -> tuple[frozenset[str], tuple[int, ...]]:
    """Return (hashes, name lengths). Lines are ``<sha256> <length>``; ``#`` starts a comment."""
    hashes: set[str] = set()
    lengths: set[int] = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        digest, length = line.split()
        hashes.add(digest)
        lengths.add(int(length))
    return frozenset(hashes), tuple(sorted(lengths))


def find_hits(text: str, hashes: frozenset[str], lengths: tuple[int, ...]) -> list[tuple[int, str]]:
    hits = []
    for number, line in enumerate(text.splitlines(), start=1):
        for match in _WORD.finditer(line):
            word = match.group().lower()
            for length in lengths:
                if len(word) >= length and name_hash(word[:length]) in hashes:
                    hits.append((number, match.group()))
                    break
    return hits


def scoped_files(repo: Repo) -> list[str]:
    listed = repo.git("ls-files", "-z", "--", *SCOPE).split("\0")
    return sorted(path for path in listed if path and not path.startswith(EXEMPT_PREFIXES))


def run(repo: Repo) -> Iterator[Finding]:
    hashes, lengths = load_denylist(repo.root / DENYLIST)
    for path in scoped_files(repo):
        try:
            text = (repo.root / path).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        for line, word in find_hits(text, hashes, lengths):
            yield Finding(_ID, path, line, f"names a hosted customer ({word})")


RULE = Rule(
    id=_ID,
    title="hosted customer named in Core",
    detector=Script(run),
    mode="ratchet",
    waivers="none",
    scope=Scope(include=SCOPE, suffixes=()),
    fix=(
        "Move customer-specific code, defaults and fixtures into that customer's AgentFlowExtension and use a "
        "neutral name here (see examples/hello_extension)."
    ),
    example="examples/hello_extension",
    rationale=(
        "Core is open source and serves every deployment; a customer's name in it leaks who the customers are and "
        "couples Core to one deployment."
    ),
)
