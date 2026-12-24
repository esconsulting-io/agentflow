"""NEUT-1/customer-names: Core never names a hosted customer (rulebook NEUT-1, roadmap A7).

Not in any tracked file: runtime code, wire keys, defaults, migration machinery, tests, CI, docs, package metadata or
the changelog. Customer-specific code belongs in that customer's AgentFlowExtension, and customer-specific notes in a
private repository.

The denylist is ``verification/customer_name_denylist.txt``: one SHA-256 of a lowercase name per line (``<sha256>
<length>``), so the open-source tree does not itself disclose who the customers are. A name matches at the start of
any letter run or camelCase word, case ignored: for a customer "acme" it catches ``ACME_TOKEN``, ``acme_persisted``,
``AcmeUS`` and ``searchAcmeEmails``, but not a name inside a longer lowercase word. Only the immutable migration
revisions (``agentflow_core/migrations/versions/``) are exempt.

Existing hits are ratcheted per file in verification/rules_baseline.json; each baselined file has its reviewed
reason in ``REASONS`` below. Add a name to the denylist with ``python scripts/check_customer_names.py --hash NAME``.
"""

from __future__ import annotations

from collections.abc import Iterator
from functools import cache
import hashlib
from pathlib import Path
import re

from rules.engine.api import Finding, Rule, Scope, Script
from rules.engine.repo import Repo

_ID = "NEUT-1/customer-names"
DENYLIST = "verification/customer_name_denylist.txt"
# Every tracked file, any file type.
SCOPE = ("**",)
EXEMPT_PREFIXES = (
    "agentflow_core/migrations/versions/",  # Hash-locked history: bytes never change.
)
_WORD = re.compile(r"[A-Za-z]+")
# Where a camelCase word starts inside a letter run: an uppercase letter after a lowercase one.
_CAMEL = re.compile(r"(?<=[a-z])[A-Z]")

_SECRET = (
    "Fallback to the old repository secret name next to its neutral replacement, until the repository swap: the "
    "current repository holds only the old secret. Remove the fallback (and this entry) after the swap."
)
# Why each baselined file still names a customer. Reviewed by a Core owner; a file leaves when its count reaches 0.
REASONS: dict[str, str] = {
    ".github/workflows/auto-promote.yml": _SECRET,
    ".github/workflows/release-cut.yml": _SECRET,
    "CHANGELOG.md": "A past release's generated notes quote a merged PR title; kept as written (owner decision).",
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


@cache  # The tree repeats a small vocabulary, so each word is hashed once.
def _names_a_customer(word: str, hashes: frozenset[str], lengths: tuple[int, ...]) -> bool:
    return any(len(word) >= length and name_hash(word[:length]) in hashes for length in lengths)


def _word_starts(run: str) -> list[int]:
    return [0, *(match.start() for match in _CAMEL.finditer(run))]


def _run_names_a_customer(run: str, hashes: frozenset[str], lengths: tuple[int, ...]) -> bool:
    return any(_names_a_customer(run[start:].lower(), hashes, lengths) for start in _word_starts(run))


def find_hits(text: str, hashes: frozenset[str], lengths: tuple[int, ...]) -> list[tuple[int, str]]:
    # Check each distinct letter run once (fast on large generated files); walk lines only when one names a customer.
    if not any(_run_names_a_customer(run, hashes, lengths) for run in set(_WORD.findall(text))):
        return []
    return [
        (number, match.group())
        for number, line in enumerate(text.splitlines(), start=1)
        for match in _WORD.finditer(line)
        if _run_names_a_customer(match.group(), hashes, lengths)
    ]


def scoped_files(repo: Repo) -> list[str]:
    listed = repo.git("ls-files", "-z").split("\0")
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
    scope=Scope(include=SCOPE, exclude=tuple(f"{prefix}**" for prefix in EXEMPT_PREFIXES), suffixes=()),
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
