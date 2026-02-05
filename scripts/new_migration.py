#!/usr/bin/env python3
"""
Create Alembic migrations with the repo's numbered revision ID convention.

This repo has historically used revision IDs like:
  037_make_attachment_conversation_nullable

Alembic does not auto-increment that format by itself, so this helper:
- Finds the highest numeric prefix in existing revision IDs
- Creates the next revision using `alembic revision --rev-id NNN_<slug> -m "<message>"`

Usage:
  python3 scripts/new_migration.py "rename artifact types"
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
VERSIONS_DIR = ROOT / "migrations" / "versions"


def _slugify(message: str) -> str:
    msg = (message or "").strip().lower()
    # Replace non-alphanumerics with underscores, collapse repeats.
    msg = re.sub(r"[^a-z0-9]+", "_", msg)
    msg = re.sub(r"_+", "_", msg).strip("_")
    return msg or "migration"


def _next_revision_prefix() -> str:
    max_n = 0
    if VERSIONS_DIR.exists():
        for path in VERSIONS_DIR.glob("*.py"):
            name = path.stem  # e.g. "037_make_attachment..."
            m = re.match(r"^(\d{3})_", name)
            if not m:
                continue
            try:
                n = int(m.group(1))
            except ValueError:
                continue
            max_n = max(max_n, n)
    return f"{max_n + 1:03d}"


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="new_migration.py",
        description="Create an Alembic migration with numbered revision ID (NNN_slug).",
    )
    parser.add_argument("message", nargs="+", help='Migration message, e.g. "add artifacts table"')
    args = parser.parse_args()

    message = " ".join(args.message).strip()
    slug = _slugify(message)
    prefix = _next_revision_prefix()
    rev_id = f"{prefix}_{slug}"

    cmd = ["alembic", "revision", "--rev-id", rev_id, "-m", message]
    print(f"Creating migration: {rev_id}")
    result = subprocess.run(cmd, cwd=str(ROOT))
    return int(result.returncode)


if __name__ == "__main__":
    raise SystemExit(main())

