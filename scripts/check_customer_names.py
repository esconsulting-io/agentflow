"""Keep hosted-customer names out of Core (rulebook NEUT-1, roadmap A7).

Core never names a hosted customer: not in runtime code, wire keys, defaults, migration machinery, tests or CI.
Customer-specific code belongs in that customer's AgentFlowExtension.

The denylist is ``verification/customer_name_denylist.txt``: one SHA-256 of a lowercase name per line, so the open
source tree does not itself disclose who the customers are. A name matches at the start of any letter run, case
ignored: for a customer "acme" it catches ``ACME_TOKEN``, ``acme_persisted`` and ``AcmeUS``, but not a name inside
a longer word. Immutable migration revisions (``migrations/versions/``) are exempt.

Existing hits are listed with a reason in ``verification/customer_name_allowlist.json``. A file may only lose hits.

    python scripts/check_customer_names.py              # gate (CI lint, pre-commit)
    python scripts/check_customer_names.py --report     # every hit with its line
    python scripts/check_customer_names.py --hash NAME  # denylist entry for a new name
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

_ROOT = Path(__file__).resolve().parents[1]
DENYLIST_PATH = _ROOT / "verification" / "customer_name_denylist.txt"
ALLOWLIST_PATH = _ROOT / "verification" / "customer_name_allowlist.json"

# Rulebook NEUT-1 scope, plus the top-level entrypoint, examples and package metadata.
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
FIX = (
    "Core must not name a hosted customer. Move customer-specific code, defaults and fixtures into that customer's "
    "AgentFlowExtension and use a neutral name here (see examples/hello_extension). A historical reference that "
    "cannot change goes in verification/customer_name_allowlist.json with a reason, reviewed by a Core owner."
)


def name_hash(name: str) -> str:
    return hashlib.sha256(name.strip().lower().encode()).hexdigest()


def load_denylist(path: Path = DENYLIST_PATH) -> tuple[frozenset[str], tuple[int, ...]]:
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


def scoped_files(root: Path = _ROOT) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z", "--", *SCOPE], cwd=root, capture_output=True, check=True, text=True
    )
    return sorted(path for path in result.stdout.split("\0") if path and not path.startswith(EXEMPT_PREFIXES))


def scan(files: Iterable[str], root: Path, hashes: frozenset[str], lengths: tuple[int, ...]) -> dict[str, list]:
    found: dict[str, list[tuple[int, str]]] = {}
    for relative in files:
        try:
            text = (root / relative).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        hits = find_hits(text, hashes, lengths)
        if hits:
            found[relative] = hits
    return found


def check(found: dict[str, list[tuple[int, str]]], allowlist: dict[str, dict]) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    shrinkable: list[str] = []
    for path, hits in sorted(found.items()):
        allowed = allowlist.get(path, {}).get("count", 0)
        if len(hits) > allowed:
            lines = ", ".join(f"{line} ({word})" for line, word in hits)
            errors.append(f"{path}: {len(hits)} customer-name hit(s), {allowed} allowlisted. Lines: {lines}")
        elif len(hits) < allowed:
            shrinkable.append(f"{path}: {allowed} -> {len(hits)}")
    counts = Counter({path: len(hits) for path, hits in found.items()})
    shrinkable.extend(f"{path}: {entry['count']} -> 0" for path, entry in sorted(allowlist.items()) if not counts[path])
    return errors, shrinkable


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--report", action="store_true", help="print every hit")
    parser.add_argument("--hash", metavar="NAME", help="print the denylist line for NAME and exit")
    args = parser.parse_args(argv)

    if args.hash:
        print(f"{name_hash(args.hash)} {len(args.hash.strip())}")
        return 0

    hashes, lengths = load_denylist()
    found = scan(scoped_files(), _ROOT, hashes, lengths)
    if args.report:
        for path, hits in sorted(found.items()):
            for line, word in hits:
                print(f"{path}:{line}: {word}")
        return 0

    allowlist = json.loads(ALLOWLIST_PATH.read_text(encoding="utf-8"))["files"]
    errors, shrinkable = check(found, allowlist)
    for error in errors:
        print(f"[NEUT-1] {error}\n  Fix: {FIX}")
    if shrinkable:
        print("Customer-name allowlist can shrink; lower these counts in verification/customer_name_allowlist.json:")
        print("\n".join(f"  {entry}" for entry in shrinkable))
    if errors:
        return 1
    print(f"Customer-name gate OK: {sum(len(h) for h in found.values())} allowlisted hit(s) in {len(found)} file(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
